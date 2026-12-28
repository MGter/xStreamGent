import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from xsgent import model_catalog
from xsgent.agent.session import SessionStore
from xsgent.app import providers
from xsgent.config import Settings, load_settings, providers_path
from xsgent.web.hub import Client, Hub, HubError


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Hub:
    monkeypatch.setattr(model_catalog, "refresh_in_background", AsyncMock())
    return Hub(settings=Settings(api_key=SecretStr("")), root=tmp_path, store=SessionStore())


async def test_missing_key_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from openai import OpenAIError

    missing = Mock(side_effect=OpenAIError("Missing credentials. Please pass an api_key"))
    monkeypatch.setattr(model_catalog, "_client", missing)
    with pytest.raises(model_catalog.ModelListError, match=r"缺少密钥.*模型来源"):
        await model_catalog.fetch_models(Settings(api_key=SecretStr("")))


async def test_named_key_round_trip(hub: Hub) -> None:
    client = Client()
    data = await hub.handle(client, "settings.get", {})
    key = "sk-test-123456789abcdef"
    data.update(apiKey=key, apiKeyName="  工作  ", disabledSkills=[])
    data["providers"].append(
        dict(id="relay", name="中转", apiKey="relay-secret", baseUrl="https://relay.test")
    )
    await hub.handle(client, "settings.save", data)
    saved = await hub.handle(client, "settings.get", {})
    assert [p["name"] for p in saved["providers"]] == ["工作", "中转"]
    assert key not in str(saved) and "relay-secret" not in str(saved)
    assert saved["providers"][0]["keyPreview"] == "sk-te…cdef"
    assert hub.settings.api_key == hub.base.api_key == SecretStr(key)
    saved.update(apiKey=" ", apiKeyName="", disabledSkills=[])
    await hub.handle(client, "settings.save", saved)
    reloaded = load_settings(env={})
    assert reloaded.api_key == SecretStr(key)
    assert reloaded.api_key_name == "工作"
    assert reloaded.providers[0].api_key == SecretStr("relay-secret")
    if sys.platform != "win32":
        assert providers_path().stat().st_mode & 0o777 == 0o600
    before = providers_path().read_bytes()
    with pytest.raises(HubError):
        await hub.handle(client, "settings.save", dict(saved, apiKey="changed", suggestCount=-1))
    assert providers_path().read_bytes() == before
    assert hub.settings.api_key == reloaded.api_key


async def test_trial_keys_are_temporary(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    client = Client()
    data = await hub.handle(client, "settings.get", {})
    data.pop("providers")
    await hub.handle(client, "settings.save", dict(data, apiKey="saved", disabledSkills=[]))
    assert load_settings(env={}).api_key == SecretStr("saved")
    listing = AsyncMock(return_value=[])
    testing = AsyncMock(return_value=providers.ProviderTest(True, "成功", ()))
    catalog = AsyncMock(return_value=[])
    monkeypatch.setattr(providers, "fetch_models", listing)
    monkeypatch.setattr(providers, "test_provider", testing)
    monkeypatch.setattr(model_catalog, "fetch_models", catalog)
    for value, expected in [(" draft ", "draft"), (" ", "saved")]:
        args = {"provider": {"id": "default", "apiKey": value}}
        await hub.handle(client, "providers.models", args)
        await hub.handle(client, "providers.test", args)
        await hub.handle(client, "settings.models", {"baseUrl": data["baseUrl"], "apiKey": value})
        for mock, index in [(listing, 1), (testing, 1), (catalog, 0)]:
            assert mock.call_args is not None
            assert mock.call_args.args[index].api_key == SecretStr(expected)
    assert hub.settings.api_key == load_settings(env={}).api_key == SecretStr("saved")
