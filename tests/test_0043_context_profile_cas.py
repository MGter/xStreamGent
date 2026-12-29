"""Web settings/CAS → disk → model catalog context profile production boundary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import SecretStr

from xsgent import model_catalog
from xsgent.agent.session import SessionStore
from xsgent.app.preferences import load_tui_settings
from xsgent.app.settings_cas import compute_settings_revision
from xsgent.config import ModelContextProfile, ProviderConfig, Settings, load_settings
from xsgent.web.hub import Client, Hub
from xsgent.web.hub_types import HubError


async def test_web_profiles_cas_roundtrip_null_thresholds_and_toml_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        'model = "demo"\napi_key = "fake-only"\nmax_context_tokens = 128000\n'
        "[model_context_profiles.demo]\nwindow_tokens = 64000\n"
        "[model_context_profiles.other]\nwindow_tokens = 90000\n",
        encoding="utf-8",
    )
    base = load_settings()
    monkeypatch.setattr(model_catalog, "model_context_window", lambda *_: 128000)
    a = Hub(settings=base, root=tmp_path, store=SessionStore(tmp_path / "a"))
    b = Hub(settings=base, root=tmp_path, store=SessionStore(tmp_path / "b"))
    client = Client()

    async def get(hub):
        return await hub.handle(client, "settings.get", {})

    def payload(got, profiles, op):
        return {
            **{
                key: got[key]
                for key in (
                    "model",
                    "baseUrl",
                    "proxy",
                    "judgeModel",
                    "userName",
                    "agentName",
                    "keys",
                )
            },
            "modelContextProfiles": profiles,
            "expectedRevision": got["settingsRevision"],
            "operationId": op,
        }

    av = await get(a)
    bv = await get(b)
    assert av["modelContextProfilesVersion"] == 1
    assert av["modelContextBaseProfiles"]["demo"]["window_tokens"] == 64000
    candidate = {
        "default/demo": {
            "window_tokens": 200000,
            "ratios": {
                "warning_pct": 30,
                "auto_compact_pct": 40,
                "keep_recent_pct": 12.5,
                "max_keep_recent_pct": 25,
                "phase_early_pct": None,
                "ordinary_early_pct": None,
            },
        },
        "other": av["modelContextProfiles"]["other"],
    }
    reply = await a.handle(client, "settings.save", payload(av, candidate, "context-1"))
    assert reply["settingsRevision"] != av["settingsRevision"]
    # The other Hub must read a fresh persisted snapshot, with explicit nulls.
    latest = await get(b)
    assert latest["modelContextProfiles"] == candidate
    prefs_path = tmp_path / "tui-settings.json"
    persisted = json.loads(prefs_path.read_text())["model_context_profiles"]
    assert persisted["default/demo"]["ratios"]["phase_early_pct"] is None
    assert persisted["default/demo"]["ratios"]["ordinary_early_pct"] is None

    runtime = load_tui_settings(load_settings())
    assert model_catalog.configured_context_budget(runtime, "demo")[0] == 200000
    assert model_catalog.effective_context_budget(runtime, "demo")[0] == 128000
    ratios = model_catalog.model_context_ratios(runtime, "demo")
    assert ratios is not None and ratios.auto_compact_pct == 40
    assert ratios.phase_early_pct is None and ratios.ordinary_early_pct is None
    before = prefs_path.read_bytes()
    rev = compute_settings_revision()
    with pytest.raises(HubError) as err:
        await b.handle(client, "settings.save", payload(bv, {}, "stale-context"))
    assert err.value.extra["code"] == "SETTINGS_CONFLICT"
    assert prefs_path.read_bytes() == before and compute_settings_revision() == rev

    invalid = (
        {"default/demo": {"window_tokens": 4096.5}},
        {"default/demo": {"window_tokens": True}},
        {"default/demo": {"ratios": {"auto_compact_pct": ""}}},
        {"default/demo": {"ratios": {"auto_compact_pct": 40}}},
        {"default/demo": {"ratios": {"phase_early_pct": 45, "ordinary_early_pct": 30}}},
        {"default/demo": {"ratios": {"auto_compact_pct": "40"}}},
        {"default/demo": {"unknown": 3}},
        {"default/demo": {"ratios": 40}},
    )
    for i, bad in enumerate(invalid):
        with pytest.raises(HubError):
            await b.handle(client, "settings.save", payload(latest, bad, f"invalid-{i}"))
        assert prefs_path.read_bytes() == before and compute_settings_revision() == rev

    # {} is a deliberate complete empty override, even if TOML has rows.
    await b.handle(client, "settings.save", payload(latest, {}, "empty-map"))
    assert json.loads(prefs_path.read_text())["model_context_profiles"] == {}
    empty = await get(a)
    assert empty["modelContextProfiles"] == {}
    assert not load_tui_settings(load_settings()).model_context_profiles

    # Null means erase the override and restore TOML base, not another empty map.
    await a.handle(client, "settings.save", payload(empty, None, "reset-base"))
    restored = await get(b)
    assert restored["modelContextProfiles"] == restored["modelContextBaseProfiles"]
    assert "model_context_profiles" not in json.loads(prefs_path.read_text())
    assert (
        model_catalog.configured_context_budget(load_tui_settings(load_settings()), "demo")[0]
        == 64000
    )


def test_stable_context_route_precedence_and_provider_rename() -> None:
    provider = ProviderConfig(
        id="provider-id",
        name="Display",
        api="openai-chat",
        base_url="https://example.test/v1",
        api_key=SecretStr("fake"),
        source="ui",
    )
    settings = Settings(
        api_key=SecretStr("fake"),
        model="Display/m",
        providers=(provider,),
        model_context_profiles={
            "Display/m": ModelContextProfile(window_tokens=60000),
            "provider-id/m": ModelContextProfile(window_tokens=180000),
        },
    )
    assert model_catalog.configured_context_budget(settings, "Display/m")[0] == 180000
    renamed = settings.model_copy(
        update={"providers": (provider.model_copy(update={"name": "Renamed"}),)}
    )
    assert model_catalog.configured_context_budget(renamed, "Renamed/m")[0] == 180000
