"""Probe boundary checks through the real settings RPC router; no network."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.app import sources
from xsgent.app.settings_cas import compute_settings_revision
from xsgent.config import Settings, speech_sources_store_path
from xsgent.web.hub import Client, Hub
from xsgent.web.hub_types import HubError


@pytest.fixture
def source_hub(tmp_path: Path) -> Hub:
    return Hub(
        settings=Settings(api_key=SecretStr("synthetic"), model="test-model"),
        root=tmp_path,
        store=SessionStore(tmp_path / "sessions"),
    )


def _ok() -> sources.SourceTestResult:
    return sources.SourceTestResult(
        ok=True,
        kind="speech",
        mode="connect",
        target_host="example.test",
        billed=False,
        message="fake success",
    )


async def test_source_probe_confirmation_snapshot_and_no_secret_error(
    source_hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Client()
    calls = []

    async def fake(draft: dict[str, Any], store: dict[str, Any], **kwargs: Any):
        calls.append((draft, store, kwargs))
        return _ok()

    monkeypatch.setattr(sources, "test_speech_source", fake)
    revision = (await source_hub.handle(client, "settings.get", {}))["settingsRevision"]

    with pytest.raises(HubError):
        await source_hub.handle(client, "speech.test", {"draft": {}})
    with pytest.raises(HubError) as unconfirmed:
        await source_hub.handle(
            client,
            "speech.test",
            {
                "draft": {},
                "confirmed": False,
                "expectedRevision": revision,
            },
        )
    assert unconfirmed.value.extra["code"] == "SOURCE_PROBE_CONFIRMATION_REQUIRED"
    with pytest.raises(HubError) as oversized:
        await source_hub.handle(
            client,
            "speech.test",
            {
                "draft": {"apiKey": "x" * 17000},
                "confirmed": True,
                "expectedRevision": revision,
            },
        )
    assert oversized.value.extra["code"] == "SOURCE_PROBE_INVALID"
    speech_sources_store_path().write_text(
        '{"schema_version":1,"enabled":false,"default_source_id":"","sources":[]}', encoding="utf8"
    )
    with pytest.raises(HubError) as stale:
        await source_hub.handle(
            client,
            "speech.test",
            {
                "draft": {},
                "confirmed": True,
                "expectedRevision": revision,
            },
        )
    assert stale.value.extra["code"] == "SETTINGS_CONFLICT"
    assert not calls
    fresh = compute_settings_revision()
    result = await source_hub.handle(
        client,
        "speech.test",
        {
            "draft": {"apiKey": "synthetic-draft"},
            "confirmed": True,
            "expectedRevision": fresh,
        },
    )
    assert result["ok"] and result["targetHost"] == "example.test"
    assert len(calls) == 1
    assert compute_settings_revision() == fresh

    async def error(*_a: Any, **_kw: Any):
        raise RuntimeError("synthetic-DONT-LEAK-key")

    monkeypatch.setattr(sources, "test_search_source", error)
    with pytest.raises(HubError) as failed:
        await source_hub.handle(
            client,
            "search.test",
            {
                "draft": {},
                "confirmed": True,
                "expectedRevision": fresh,
            },
        )
    assert failed.value.extra["code"] == "SOURCE_PROBE_FAILED"
    assert "DONT-LEAK" not in str(failed.value)


async def test_source_probe_disconnect_keeps_slot_until_settled(
    source_hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Client()
    entered = asyncio.Event()
    release = asyncio.Event()
    count = 0

    async def fake(*_a: Any, **_kw: Any):
        nonlocal count
        count += 1
        if count == 2:
            entered.set()
        await release.wait()
        return _ok()

    monkeypatch.setattr(sources, "test_speech_source", fake)
    revision = (await source_hub.handle(client, "settings.get", {}))["settingsRevision"]
    args = {"draft": {}, "confirmed": True, "expectedRevision": revision}
    first = asyncio.create_task(source_hub.handle(client, "speech.test", args))
    second = asyncio.create_task(source_hub.handle(client, "speech.test", args))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(HubError) as busy:
            await source_hub.handle(client, "speech.test", args)
        assert busy.value.extra["code"] == "SOURCE_PROBE_BUSY"
        assert count == 2
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
    await asyncio.sleep(0)
    assert (await source_hub.handle(client, "speech.test", args))["ok"]
    assert count == 3
