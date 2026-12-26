"""网页搜索设置持久化、优先级、脱敏与两阶段原子校验测试（Phase C）。"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.app.preferences import load_tui_settings
from xsgent.app.settings import (
    SettingsSaveRequest,
    save_all_settings,
    web_search_settings_payload,
)
from xsgent.config import (
    ProviderConfig,
    Settings,
    load_settings,
    load_web_search_store,
    save_web_search_store,
    web_search_store_path,
)
from xsgent.web.hub import Client, Hub, HubError


def _base_settings(**overrides: Any) -> Settings:
    kwargs: dict[str, Any] = {
        "api_key": SecretStr("sk-test-main"),
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _save_req(base: Settings, **overrides: Any) -> SettingsSaveRequest:
    kwargs: dict[str, Any] = {
        "base": base,
        "model": base.model,
        "base_url": base.base_url,
        "proxy": "",
        "judge_model": "",
        "user_name": base.user_name,
        "agent_name": base.agent_name,
        "env": {},
    }
    kwargs.update(overrides)
    return SettingsSaveRequest(**kwargs)


def test_web_search_store_permissions_and_atomic_write(
    _isolated_xsgent_home: Path,
) -> None:
    """web-search.json 原子写入且权限为 0600，同时过滤未知键与空 api_key。"""
    save_web_search_store(
        {
            "provider": "deepseek",
            "api_key": "sk-ds-0123456789abcdef",
            "max_results": 8,
            "unknown_junk": "should-drop",
            "model": None,
        }
    )
    path = web_search_store_path()
    assert path == _isolated_xsgent_home / "web-search.json"
    assert path.exists()
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600
    raw = json.loads(path.read_text(encoding="utf8"))
    assert raw == {
        "provider": "deepseek",
        "api_key": "sk-ds-0123456789abcdef",
        "max_results": 8,
    }
    assert load_web_search_store() == raw
    # 无残留临时文件
    assert not list(_isolated_xsgent_home.glob(".web-search-*.json"))

    # 空 api_key 不落盘
    save_web_search_store(
        {"provider": "searxng", "base_url": "http://127.0.0.1:8080", "api_key": ""}
    )
    assert "api_key" not in load_web_search_store()


def test_web_search_precedence_env_over_toml_over_store_over_default(
    _isolated_xsgent_home: Path,
) -> None:
    """读取优先级严格为：env > config.toml [web_search] > web-search.json > 默认值。"""
    cfg_path = _isolated_xsgent_home / "config.toml"
    base_env = {"XSGENT_API_KEY": "sk-main"}

    # 1. 默认：未配置且无 DeepSeek 来源 → None
    s_default = load_settings(env=base_env, path=cfg_path)
    assert s_default.web_search is None

    # 2. web-search.json 生效
    save_web_search_store(
        {
            "enabled": True,
            "provider": "deepseek",
            "api_key": "sk-store-key-12345678",
            "max_results": 12,
            "search_max_queries": 4,
            "timeout_seconds": 33.0,
            "fetch": False,
            "send_original_question": True,
        }
    )
    s_store = load_settings(env=base_env, path=cfg_path)
    assert s_store.web_search is not None
    assert s_store.web_search.provider == "deepseek"
    assert s_store.web_search.api_key is not None
    assert s_store.web_search.api_key.get_secret_value() == "sk-store-key-12345678"
    assert s_store.web_search.max_results == 12
    assert s_store.web_search.search_max_queries == 4
    assert s_store.web_search.timeout_seconds == 33.0
    assert s_store.web_search.fetch is False
    assert s_store.web_search.send_original_question is True

    # 3. config.toml [web_search] 整体接管并优先于 web-search.json（不串 key）
    cfg_path.write_text(
        "[web_search]\n"
        'provider = "tavily"\n'
        'api_key = "sk-toml-key-abcdef01"\n'
        "max_results = 7\n",
        encoding="utf8",
    )
    s_toml = load_settings(env=base_env, path=cfg_path)
    assert s_toml.web_search is not None
    assert s_toml.web_search.provider == "tavily"
    assert s_toml.web_search.api_key is not None
    assert s_toml.web_search.api_key.get_secret_value() == "sk-toml-key-abcdef01"
    assert s_toml.web_search.max_results == 7
    # 未混入 web-search.json 的旧值
    assert s_toml.web_search.search_max_queries == 10
    assert s_toml.web_search.timeout_seconds == 20.0
    assert s_toml.web_search.fetch is True
    assert s_toml.web_search.send_original_question is False

    # 4. 环境变量优先于 config.toml 与 web-search.json
    s_env = load_settings(
        env={
            **base_env,
            "XSGENT_WEB_SEARCH_PROVIDER": "deepseek-official",
            "XSGENT_WEB_SEARCH_API_KEY": "sk-env-key-9999999999",
            "XSGENT_WEB_SEARCH_MAX_RESULTS": "25",
            "XSGENT_WEB_SEARCH_MODEL": "custom-search-model",
        },
        path=cfg_path,
    )
    assert s_env.web_search is not None
    assert s_env.web_search.provider == "deepseek-official"
    assert s_env.web_search.api_key is not None
    assert s_env.web_search.api_key.get_secret_value() == "sk-env-key-9999999999"
    assert s_env.web_search.max_results == 25
    assert s_env.web_search.model == "custom-search-model"


def test_web_search_settings_key_keep_clear_and_masking(
    _isolated_xsgent_home: Path,
) -> None:
    """settings.get 不泄露明文 key；留空保留旧 key，显式清除标记可清空。"""
    base = _base_settings()
    secret = "sk-ds-secret-0123456789abcdef"

    # 首次保存：写入 key
    r1 = save_all_settings(
        _save_req(
            base,
            web_search={
                "enabled": True,
                "provider": "deepseek",
                "apiKey": secret,
                "maxResults": 15,
                "searchMaxQueries": 6,
                "timeoutSeconds": 25.5,
                "fetch": True,
                "sendOriginalQuestion": True,
            },
        )
    )
    assert r1.settings.web_search is not None
    assert r1.settings.web_search.api_key is not None
    assert r1.settings.web_search.api_key.get_secret_value() == secret
    assert r1.settings.web_search.max_results == 15
    assert r1.settings.web_search.search_max_queries == 6
    assert r1.settings.web_search.timeout_seconds == 25.5

    # 脱敏回显绝不包含明文 key
    payload = web_search_settings_payload(r1.settings, env={})
    assert "api_key" not in payload and "apiKey" not in payload
    assert secret not in json.dumps(payload)
    assert "0123456789" not in json.dumps(payload)
    assert payload["hasKey"] is True
    assert payload["hasStoredKey"] is True
    assert payload["keyPreview"] == "sk-ds…cdef"
    assert payload["storedKeyPreview"] == "sk-ds…cdef"
    assert payload["keySource"] == "web-search.json"
    assert payload["configSource"] == "web-search.json"
    assert payload["lockedByConfigToml"] is False

    # 留空 apiKey 更新其他字段：保留原有 key
    r2 = save_all_settings(
        _save_req(
            base,
            current=r1.settings,
            web_search={
                "enabled": True,
                "provider": "deepseek-official",
                "model": "deepseek-v4-flash",
                "apiKey": "",
                "maxResults": 20,
            },
        )
    )
    assert r2.settings.web_search is not None
    assert r2.settings.web_search.provider == "deepseek-official"
    assert r2.settings.web_search.api_key is not None
    assert r2.settings.web_search.api_key.get_secret_value() == secret
    assert r2.settings.web_search.max_results == 20
    assert load_web_search_store()["api_key"] == secret

    # 启用状态下清空 key 且无替代来源 → 两阶段拒绝且旧文件未被破坏
    before = web_search_store_path().read_bytes()
    with pytest.raises(ValueError, match="api_key"):
        save_all_settings(
            _save_req(
                base,
                current=r2.settings,
                web_search={"enabled": True, "clearApiKey": True},
            )
        )
    assert web_search_store_path().read_bytes() == before

    # 同时传新 key 与 clearApiKey → 拒绝
    with pytest.raises(ValueError, match="不能同时"):
        save_all_settings(
            _save_req(
                base,
                current=r2.settings,
                web_search={"enabled": False, "apiKey": "sk-new-12345", "clearApiKey": True},
            )
        )
    assert web_search_store_path().read_bytes() == before

    # 显式关闭并清空 key → 成功删除 api_key
    r3 = save_all_settings(
        _save_req(
            base,
            current=r2.settings,
            web_search={"enabled": False, "provider": "", "clearApiKey": True},
        )
    )
    assert r3.settings.web_search is None
    assert "api_key" not in load_web_search_store()
    assert load_web_search_store()["enabled"] is False


@pytest.mark.parametrize(
    ("label", "ws_payload"),
    [
        ("非法 provider", {"enabled": True, "provider": "bing"}),
        ("max_results 过大", {"enabled": True, "provider": "deepseek", "maxResults": 51}),
        ("max_results 为 0", {"enabled": True, "provider": "deepseek", "maxResults": 0}),
        ("max_results 布尔值", {"enabled": True, "provider": "deepseek", "maxResults": True}),
        (
            "search_max_queries 越界",
            {"enabled": True, "provider": "deepseek", "searchMaxQueries": 11},
        ),
        ("timeout_seconds 越界", {"enabled": True, "provider": "deepseek", "timeoutSeconds": 121}),
        ("timeout_seconds 为 0", {"enabled": True, "provider": "deepseek", "timeoutSeconds": 0}),
        ("不存在的 source", {"enabled": True, "provider": "deepseek", "source": "no-such"}),
        ("非法 base_url", {"enabled": True, "provider": "deepseek", "baseUrl": "ftp://bad.host"}),
        ("禁用状态仍校验 source", {"enabled": False, "provider": "deepseek", "source": "missing"}),
        (
            "searxng 缺 base_url",
            {"enabled": True, "provider": "searxng", "baseUrl": ""},
        ),
    ],
)
def test_web_search_two_phase_validation_rejects_without_writing(
    _isolated_xsgent_home: Path,
    label: str,
    ws_payload: dict[str, Any],
) -> None:
    """任一 web_search 字段非法时拒绝保存，且不修改已有 web-search.json 或 tui-settings.json。"""
    del label
    save_web_search_store(
        {"enabled": True, "provider": "deepseek", "api_key": "sk-keep-1234567890abcdef"}
    )
    store_before = web_search_store_path().read_bytes()
    with pytest.raises(ValueError):
        save_all_settings(
            _save_req(
                _base_settings(),
                model="gpt-4o",
                web_search=ws_payload,
            )
        )
    assert web_search_store_path().read_bytes() == store_before
    assert not (_isolated_xsgent_home / "tui-settings.json").exists()


def test_config_toml_web_search_is_readonly_priority(
    _isolated_xsgent_home: Path,
) -> None:
    """config.toml 存在 [web_search] 时只读优先：未改 web_search 可存其他项，改动则拒绝。"""
    cfg_path = _isolated_xsgent_home / "config.toml"
    toml_text = (
        "[web_search]\n"
        'provider = "deepseek"\n'
        'api_key = "sk-toml-locked-1234567890"\n'
        "max_results = 9\n"
    )
    cfg_path.write_text(toml_text, encoding="utf8")
    loaded = load_settings(env={"XSGENT_API_KEY": "sk-main"}, path=cfg_path)
    payload = web_search_settings_payload(loaded, env={}, path=cfg_path)
    assert payload["lockedByConfigToml"] is True
    assert payload["configSource"] == "config.toml"
    assert payload["keySource"] == "config.toml"
    assert "1234567890" not in json.dumps(payload)

    # 原样回传脱敏快照 + 修改聊天模型 → 允许保存聊天模型且不写 web-search.json / 不改 config.toml
    r_ok = save_all_settings(
        _save_req(
            loaded,
            model="gpt-4o",
            config_file_path=cfg_path,
            web_search=payload,
        )
    )
    assert r_ok.settings.model == "gpt-4o"
    assert cfg_path.read_text(encoding="utf8") == toml_text
    assert not web_search_store_path().exists()

    # 尝试修改 web_search 字段 → 拒绝且不覆盖 config.toml / 不写 web-search.json
    with pytest.raises(ValueError, match=r"config\.toml"):
        save_all_settings(
            _save_req(
                loaded,
                model="other",
                config_file_path=cfg_path,
                web_search={**payload, "maxResults": 15},
            )
        )
    assert cfg_path.read_text(encoding="utf8") == toml_text
    assert not web_search_store_path().exists()

    # 尝试修改 apiKey → 拒绝
    with pytest.raises(ValueError, match=r"config\.toml"):
        save_all_settings(
            _save_req(
                loaded,
                config_file_path=cfg_path,
                web_search={"apiKey": "sk-override-1234567890"},
            )
        )
    assert cfg_path.read_text(encoding="utf8") == toml_text
    assert not web_search_store_path().exists()


def test_web_search_source_reuse_and_aux_web_digest(
    _isolated_xsgent_home: Path,
) -> None:
    """支持通过 source 复用模型来源密钥，并持久化 aux_models.web_digest。"""
    ds_provider = ProviderConfig(
        id="ds",
        name="DeepSeek",
        base_url="https://api.deepseek.com/v1",
        api_key=SecretStr("sk-provider-ds-0123456789"),
        source="ui",
    )
    base = _base_settings(providers=(ds_provider,))
    saved = save_all_settings(
        _save_req(
            base,
            aux_models={"web_digest": "ds/deepseek-chat"},
            web_search={
                "enabled": True,
                "provider": "deepseek-official",
                "source": "ds",
                "model": "deepseek-v4-flash",
            },
        )
    )
    assert saved.settings.aux_models.web_digest == "ds/deepseek-chat"
    assert saved.settings.web_search is not None
    assert saved.settings.web_search.source == "ds"
    assert saved.settings.web_search.api_key is not None
    assert saved.settings.web_search.api_key.get_secret_value() == "sk-provider-ds-0123456789"
    # load_tui_settings 可恢复 aux_models.web_digest
    reloaded = load_tui_settings(base)
    assert reloaded.aux_models.web_digest == "ds/deepseek-chat"


async def test_web_hub_settings_get_save_web_search_round_trip(
    _isolated_xsgent_home: Path,
    tmp_path: Path,
) -> None:
    """经 Web Hub 契约：settings.get 返回脱敏 webSearch，settings.save 落盘 web-search.json。"""
    settings = _base_settings()
    root = tmp_path / "work"
    root.mkdir()
    hub = Hub(settings=settings, root=root, store=SessionStore(tmp_path / "sessions"))
    client = Client()
    secret = "sk-hub-ds-abcdef0123456789"
    try:
        data = await hub.handle(client, "settings.get", {})
        assert "webSearch" in data
        assert "web_digest" in data["auxModels"]
        assert data["webSearch"]["lockedByConfigToml"] is False

        # 非法字段返回可读 HubError，且未写盘
        with pytest.raises(HubError, match="max_results"):
            await hub.handle(
                client,
                "settings.save",
                {
                    **data,
                    "disabledSkills": [],
                    "webSearch": {"enabled": True, "provider": "deepseek", "maxResults": 99},
                },
            )
        assert not web_search_store_path().exists()

        # 合法保存：脱敏回显、权限 0600、hub.settings.web_search 立即更新
        await hub.handle(
            client,
            "settings.save",
            {
                **data,
                "disabledSkills": [],
                "auxModels": {**data["auxModels"], "web_digest": "fast-digest"},
                "webSearch": {
                    "enabled": True,
                    "provider": "deepseek",
                    "apiKey": secret,
                    "maxResults": 10,
                    "searchMaxQueries": 5,
                    "timeoutSeconds": 30,
                    "fetch": True,
                    "sendOriginalQuestion": False,
                },
            },
        )
        assert hub.settings.aux_models.web_digest == "fast-digest"
        assert hub.settings.web_search is not None
        assert hub.settings.web_search.max_results == 10
        assert stat.S_IMODE(os.stat(web_search_store_path()).st_mode) == 0o600

        after = await hub.handle(client, "settings.get", {})
        assert secret not in json.dumps(after)
        assert after["auxModels"]["web_digest"] == "fast-digest"
        assert after["webSearch"]["hasKey"] is True
        assert after["webSearch"]["hasStoredKey"] is True
        assert after["webSearch"]["keyPreview"] == "sk-hu…6789"
        assert after["webSearch"]["maxResults"] == 10
        assert after["webSearch"]["searchMaxQueries"] == 5
        assert after["webSearch"]["timeoutSeconds"] == 30.0
    finally:
        await hub.aclose()
