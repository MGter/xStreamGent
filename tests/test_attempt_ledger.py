"""1B 物理 attempt 可计价账本与去重对账测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.session import SessionStore
from xsgent.app.audit.diagnostics import inspect_calls
from xsgent.app.audit.economics import reconcile_physical_attempt_ledger
from xsgent.config import ModelPrice
from xsgent.request_budget import AttemptTrace


def test_attempt_trace_payload_includes_attempt_id_sent_and_usage() -> None:
    trace = AttemptTrace(request_id="req-abc", attempt=1, route="anthropic", started_mono=10.0)
    trace.note_usage(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "total_tokens": 1100,
            "cached_tokens": 200,
            "cache_write_tokens": 300,
        }
    )
    trace.finish(11.5, status="ok")
    payload = trace.to_payload()
    assert payload["attempt_id"] == "req-abc:a1"
    assert payload["sent"] is None
    assert payload["usage_known"] is True
    assert payload["usage"]["cache_write_tokens"] == 300


def test_reconcile_physical_attempt_ledger_dedup_pre_send_and_unknown() -> None:
    prices = {
        "claude-sonnet-4-5": ModelPrice(
            model="claude-sonnet-4-5",
            input_per_million=3.0,
            cached_input_per_million=0.3,
            cache_write_per_million=3.75,
            output_per_million=15.0,
        )
    }
    attempts = [
        # Pre-send rejection -> not billed
        {
            "attempt_id": "req-1:a0",
            "request_id": "req-1",
            "attempt": 0,
            "model": "claude-sonnet-4-5",
            "status": "rejected",
            "sent": False,
        },
        # Sent attempt 1 (failed stream after reporting partial usage)
        {
            "attempt_id": "req-1:a1",
            "request_id": "req-1",
            "attempt": 1,
            "model": "claude-sonnet-4-5",
            "status": "error",
            "sent": True,
            "usage": {
                "prompt_tokens": 100_000,
                "completion_tokens": 0,
                "total_tokens": 100_000,
                "cached_tokens": 0,
                "cache_write_tokens": 100_000,
            },
        },
        # Duplicate replay of req-1:a1 -> must be skipped
        {
            "attempt_id": "req-1:a1",
            "request_id": "req-1",
            "attempt": 1,
            "model": "claude-sonnet-4-5",
            "status": "error",
            "sent": True,
            "usage": {
                "prompt_tokens": 100_000,
                "completion_tokens": 0,
                "total_tokens": 100_000,
                "cached_tokens": 0,
                "cache_write_tokens": 100_000,
            },
        },
        # Sent attempt 2 (succeeded, cache hit)
        {
            "attempt_id": "req-1:a2",
            "request_id": "req-1",
            "attempt": 2,
            "model": "claude-sonnet-4-5",
            "status": "ok",
            "sent": True,
            "usage": {
                "prompt_tokens": 100_000,
                "completion_tokens": 10_000,
                "total_tokens": 110_000,
                "cached_tokens": 100_000,
                "cache_write_tokens": 0,
            },
        },
    ]

    ledger = reconcile_physical_attempt_ledger(attempts, rates=prices)
    assert ledger["unbillable_pre_send_attempts"] == 1
    assert ledger["duplicate_attempts_skipped"] == 1
    assert ledger["sent_attempts"] == 2
    assert ledger["priced_attempts"] == 2
    assert ledger["unknown_attempts"] == 0
    assert ledger["complete"] is True
    # a1: 100k write * 3.75 = 0.375; a2: 100k cached * 0.3 + 10k out * 15 = 0.03 + 0.15 = 0.18
    assert ledger["known_cost_envelope"]["unknown"] is False
    assert ledger["known_cost_envelope"]["value"] == pytest.approx(0.555)

    # Adding an attempt with missing usage must fail-closed (unknown=True, value=None)
    attempts_with_unknown = [
        *attempts,
        {
            "attempt_id": "req-2:a1",
            "request_id": "req-2",
            "attempt": 1,
            "model": "claude-sonnet-4-5",
            "status": "timeout",
            "sent": True,
        },
    ]
    partial = reconcile_physical_attempt_ledger(attempts_with_unknown, rates=prices)
    assert partial["complete"] is False
    assert partial["unknown_attempts"] == 1
    assert partial["known_cost_envelope"]["unknown"] is True
    assert partial["known_cost_envelope"]["value"] is None
    assert partial["known_cost_envelope"]["known_partial_usd"] == pytest.approx(0.555)


def test_inspect_calls_surfaces_physical_attempt_ledger(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    session = store.create(ws)
    session.set_model("claude-sonnet-4-5")
    session.record_telemetry(
        "llm/physical_attempt",
        {
            "attempt_id": "req-z:a1",
            "request_id": "req-z",
            "attempt": 1,
            "model": "claude-sonnet-4-5",
            "purpose": "main",
            "status": "ok",
            "sent": True,
            "duration_ms": 420,
            "usage": {
                "prompt_tokens": 10_000,
                "completion_tokens": 1_000,
                "total_tokens": 11_000,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
            },
        },
    )
    prices = {
        "claude-sonnet-4-5": ModelPrice(
            model="claude-sonnet-4-5",
            input_per_million=3.0,
            cached_input_per_million=0.3,
            cache_write_per_million=3.75,
            output_per_million=15.0,
        )
    }
    doc = inspect_calls(store, session.id, prices=prices)
    assert doc["billing_scope"] == "physical_attempt_ledger"
    assert doc["attempt_ledger"]["complete"] is True
    assert doc["attempt_ledger"]["priced_attempts"] == 1
    assert doc["metrics"]["physical_attempt_cost_usd"]["unknown"] is False
    assert doc["metrics"]["physical_attempt_cost_usd"]["value"] == pytest.approx(0.045)


def test_physical_ledger_unknown_transport_and_conflicting_replay() -> None:
    prices = {"m": ModelPrice(model="m", input_per_million=1, output_per_million=2)}
    row = {
        "attempt_id": "a",
        "model": "m",
        "sent": True,
        "status": "ok",
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 1,
            "total_tokens": 11,
            "cached_tokens": 0,
        },
    }
    for items in (
        [row, {**row, "sent": None, "attempt_id": "b"}],
        [row, {**row, "usage": {"prompt_tokens": 0}}],
        [{**row, "usage": {"prompt_tokens": 100}}],
    ):
        report = reconcile_physical_attempt_ledger(items, rates=prices)
        assert report["complete"] is False
        assert report["known_cost_envelope"]["value"] is None
    report = reconcile_physical_attempt_ledger([row], rates=prices, missing_logical_calls=1)
    assert report["complete"] is False


async def test_real_sdk_transport_records_each_retry_and_exact_final_usage(monkeypatch) -> None:
    import json

    import httpx2
    from openai import AsyncOpenAI
    from pydantic import SecretStr

    from xsgent.config import Settings
    from xsgent.llm import LLM, TurnComplete, _on_http_request, _on_http_response

    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx2.Response(
                429,
                json={"error": {"message": "retry"}},
                request=request,
                headers={"Retry-After": "0.001"},
            )
        rows = [
            {
                "id": "chatcmpl-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "m",
                "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
            },
            {
                "id": "chatcmpl-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "m",
                "choices": [],
                "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
            },
        ]
        body = "".join("data: " + json.dumps(row) + "\n\n" for row in rows) + "data: [DONE]\n\n"
        return httpx2.Response(
            200,
            content=body.encode(),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    # SDK's real event hooks, but transport entirely local.
    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler),
        event_hooks={"request": [_on_http_request], "response": [_on_http_response]},
    )
    sdk = AsyncOpenAI(
        api_key="synthetic", base_url="https://example.invalid/v1", http_client=http, max_retries=1
    )
    llm = LLM(
        Settings(api_key=SecretStr("synthetic"), base_url="https://example.invalid/v1", model="m")
    )
    monkeypatch.setattr(llm, "_api", lambda *a, **kw: sdk)
    try:
        events = [ev async for ev in llm.stream_turn([{"role": "user", "content": "hello"}])]
        assert isinstance(events[-1], TurnComplete)
        rows = llm.last_physical_attempts
        assert calls == len(rows) == 2
        assert rows[0]["sent"] is True and "usage" not in rows[0]
        assert rows[1]["sent"] is True and rows[1]["usage"]["total_tokens"] == 11
        assert rows[0]["attempt_id"] != rows[1]["attempt_id"]
        assert llm.last_wire_prefix_proof is not None
        prices = {"m": ModelPrice(model="m", input_per_million=1, output_per_million=2)}
        assert not reconcile_physical_attempt_ledger(rows, rates=prices)["complete"]
    finally:
        await sdk.close()


async def test_adapter_transport_error_then_retry_records_unknown_first_attempt(
    monkeypatch,
) -> None:
    import json

    import httpx2
    from pydantic import SecretStr

    from xsgent import protocols
    from xsgent.config import Settings
    from xsgent.llm import LLM, TurnComplete

    calls = 0

    def handler(request: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx2.ConnectError("synthetic transport error", request=request)
        events = [
            {
                "type": "message_start",
                "message": {
                    "model": "m",
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                    },
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "ok"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        ]
        body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx2.Response(
            200,
            content=body.encode(),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    async def no_sleep(_delay: float) -> None:
        pass

    monkeypatch.setattr(
        protocols,
        "new_client",
        lambda _ep: httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    monkeypatch.setattr("xsgent.protocols._http._sleep", no_sleep)
    llm = LLM(
        Settings(
            api_key=SecretStr("synthetic"),
            base_url="https://example.invalid/v1",
            model="m",
            api="anthropic",
            llm_max_retries=1,
        )
    )
    events = [ev async for ev in llm.stream_turn([{"role": "user", "content": "hello"}])]
    assert isinstance(events[-1], TurnComplete)
    rows = llm.last_physical_attempts
    assert calls == len(rows) == 2
    assert rows[0]["sent"] is None and "usage" not in rows[0]
    assert rows[1]["sent"] is True and rows[1]["usage"]["total_tokens"] == 11
    assert llm.last_wire_prefix_proof is not None
    assert llm.last_wire_prefix_proof["basis"] == "outbound_http_json_hmac"
