"""1C real outbound wire prefix proof and compatibility-domain verification tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.session import SessionStore
from xsgent.app.audit.context_roi import analyze_wire_prefix_proof
from xsgent.app.audit.diagnostics import inspect_context
from xsgent.llm import compute_wire_prefix_proof


def test_wire_prefix_proof_append_only_preserved_and_zero_plaintext_leak() -> None:
    secret_canary = "CANARY_SUPER_SECRET_TOKEN_994812"
    body1 = {
        "model": "gpt-4o",
        "messages": [
            {"role": "system", "content": f"System prompt {secret_canary}"},
            {"role": "user", "content": "Read file A"},
        ],
        "tools": [{"type": "function", "function": {"name": "read_file"}}],
    }
    body2 = {
        "model": "gpt-4o",
        "messages": [
            {"role": "system", "content": f"System prompt {secret_canary}"},
            {"role": "user", "content": "Read file A"},
            {"role": "assistant", "content": "Done reading"},
            {"role": "user", "content": "Now edit file B"},
        ],
        "tools": [{"type": "function", "function": {"name": "read_file"}}],
    }
    p1 = compute_wire_prefix_proof(
        body1,
        protocol="openai_chat",
        provider="openai",
        model="gpt-4o",
        privacy_enabled=True,
        privacy_scope_generation=1,
    )
    p2 = compute_wire_prefix_proof(
        body2,
        protocol="openai_chat",
        provider="openai",
        model="gpt-4o",
        privacy_enabled=True,
        privacy_scope_generation=1,
    )

    # Zero plaintext or secret leakage in persisted proof
    serialized = json.dumps([p1, p2], ensure_ascii=False)
    assert secret_canary not in serialized
    assert "Read file A" not in serialized
    assert "read_file" not in serialized

    result = analyze_wire_prefix_proof(
        [
            {
                "purpose": "main",
                "status": "ok",
                "step": 1,
                "turn_id": "t1",
                "wire_prefix_proof": p1,
            },
            {
                "purpose": "main",
                "status": "ok",
                "step": 2,
                "turn_id": "t1",
                "wire_prefix_proof": p2,
            },
        ]
    )
    assert result["observed_calls"] == 2
    assert result["comparable_transitions"] == 1
    assert result["preserved_transitions"] == 1
    assert result["broken_transitions"] == 0
    assert result["preservation_rate"]["value"] == 1.0
    assert result["preservation_rate"]["unknown"] is False


def test_wire_prefix_proof_detects_mid_prefix_mutation_and_system_tool_break() -> None:
    p1 = compute_wire_prefix_proof(
        {
            "system": "Anthropic system",
            "tools": [{"name": "bash"}],
            "messages": [
                {"role": "user", "content": "step 1"},
                {"role": "assistant", "content": "tool result raw"},
            ],
        },
        protocol="anthropic",
        provider="anthropic",
        model="claude-sonnet-4",
    )
    # Earlier message mutated (e.g., rolling tool fold changed index 1)
    p2 = compute_wire_prefix_proof(
        {
            "system": "Anthropic system",
            "tools": [{"name": "bash"}],
            "messages": [
                {"role": "user", "content": "step 1"},
                {"role": "assistant", "content": "[folded tool result]"},
                {"role": "user", "content": "step 2"},
            ],
        },
        protocol="anthropic",
        provider="anthropic",
        model="claude-sonnet-4",
    )
    # Tools schema changed
    p3 = compute_wire_prefix_proof(
        {
            "system": "Anthropic system",
            "tools": [{"name": "bash"}, {"name": "edit"}],
            "messages": [
                {"role": "user", "content": "step 1"},
                {"role": "assistant", "content": "[folded tool result]"},
                {"role": "user", "content": "step 2"},
            ],
        },
        protocol="anthropic",
        provider="anthropic",
        model="claude-sonnet-4",
    )

    result = analyze_wire_prefix_proof(
        [
            {"purpose": "main", "status": "ok", "step": 1, "wire_prefix_proof": p1},
            {"purpose": "main", "status": "ok", "step": 2, "wire_prefix_proof": p2},
            {"purpose": "main", "status": "ok", "step": 3, "wire_prefix_proof": p3},
        ]
    )
    assert result["comparable_transitions"] == 2
    assert result["broken_transitions"] == 2
    assert result["breaks"][0]["stage"] == "message_prefix_mutated"
    assert result["breaks"][0]["first_diverged_index"] == 1
    assert result["breaks"][0]["common_prefix_messages"] == 1
    assert result["breaks"][1]["stage"] == "system_or_tools"
    assert result["breaks"][1]["common_prefix_messages"] == 0
    assert result["preservation_rate"]["value"] == 0.0


def test_wire_prefix_proof_domain_switch_and_missing_are_incomparable_not_false_breaks() -> None:
    p1 = compute_wire_prefix_proof(
        {"instructions": "sys", "input": [{"role": "user", "content": "hi"}]},
        protocol="openai_responses",
        provider="openai",
        model="gpt-5",
        privacy_enabled=True,
        privacy_scope_generation=1,
    )
    # Privacy scope generation bumped -> new compatibility domain
    p2 = compute_wire_prefix_proof(
        {"instructions": "sys", "input": [{"role": "user", "content": "hi"}]},
        protocol="openai_responses",
        provider="openai",
        model="gpt-5",
        privacy_enabled=True,
        privacy_scope_generation=2,
    )

    result = analyze_wire_prefix_proof(
        [
            {"purpose": "main", "status": "ok", "step": 1, "wire_prefix_proof": p1},
            {"purpose": "main", "status": "ok", "step": 2, "wire_prefix_proof": p2},
            {"purpose": "main", "status": "ok", "step": 3},  # legacy event without proof
        ]
    )
    assert result["domain_switch_transitions"] == 1
    assert result["unknown_transitions"] == 1
    assert result["comparable_transitions"] == 0
    assert result["broken_transitions"] == 0
    assert result["preservation_rate"]["unknown"] is True
    assert result["preservation_rate"]["value"] is None


def test_inspect_context_surfaces_wire_prefix_proof(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    p1 = compute_wire_prefix_proof(
        {"systemInstruction": "gemini sys", "contents": [{"role": "user", "parts": ["a"]}]},
        protocol="gemini",
        provider="google",
        model="gemini-2.5-pro",
    )
    p2 = compute_wire_prefix_proof(
        {
            "systemInstruction": "gemini sys",
            "contents": [
                {"role": "user", "parts": ["a"]},
                {"role": "model", "parts": ["b"]},
            ],
        },
        protocol="gemini",
        provider="google",
        model="gemini-2.5-pro",
    )
    session.record_telemetry(
        "llm/call",
        {
            "step": 1,
            "purpose": "main",
            "status": "ok",
            "model": "gemini-2.5-pro",
            "usage": {"prompt_tokens": 1000, "cached_tokens": 0},
            "wire_prefix_proof": p1,
        },
    )
    session.record_telemetry(
        "llm/call",
        {
            "step": 2,
            "purpose": "main",
            "status": "ok",
            "model": "gemini-2.5-pro",
            "usage": {"prompt_tokens": 1400, "cached_tokens": 900},
            "wire_prefix_proof": p2,
        },
    )

    diag: dict[str, Any] = inspect_context(store, session.id)
    assert diag["wire_prefix_proof"]["preserved_transitions"] == 1
    assert diag["metrics"]["wire_prefix_preservation_rate"]["value"] == 1.0
    assert diag["metrics"]["wire_prefix_preservation_rate"]["unknown"] is False


@pytest.mark.parametrize("protocol", ["openai_chat", "anthropic", "openai_responses", "gemini"])
def test_wire_prefix_proof_deterministic_across_protocols(protocol: str) -> None:
    body = {"messages": [{"role": "user", "content": "hello"}], "tools": [{"name": "t"}]}
    a = compute_wire_prefix_proof(body, protocol=protocol, provider="p", model="m")
    b = compute_wire_prefix_proof(body, protocol=protocol, provider="p", model="m")
    assert a == b


def test_endpoint_key_and_malformed_proof_cannot_claim_same_prefix() -> None:
    body = {"messages": [{"role": "user", "content": "secret"}], "metadata": {"variant": 1}}
    kwargs: dict[str, Any] = {"protocol": "openai_chat", "provider": "p", "model": "m"}
    first = compute_wire_prefix_proof(
        body, **kwargs, endpoint="https://a.invalid", credential="key1"
    )
    second = compute_wire_prefix_proof(
        body, **kwargs, endpoint="https://b.invalid", credential="key2"
    )
    assert first["compat_domain_sha256"] != second["compat_domain_sha256"]
    assert "key1" not in json.dumps(first)
    invalid = {**first, "message_count": 100}
    report = analyze_wire_prefix_proof(
        [{"wire_prefix_proof": first}, {"wire_prefix_proof": invalid}]
    )
    assert report["unknown_transitions"] == 1
    assert report["preserved_transitions"] == 0
    altered = compute_wire_prefix_proof(
        {**body, "metadata": {"variant": 2}},
        **kwargs,
        endpoint="https://a.invalid",
        credential="key1",
    )
    report = analyze_wire_prefix_proof(
        [{"wire_prefix_proof": first}, {"wire_prefix_proof": altered}]
    )
    assert report["broken_transitions"] == 1
