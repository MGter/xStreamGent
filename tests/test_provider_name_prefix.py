"""验证模型全名拼接规则：默认来源保留接口原名，其他来源优先按来源名称拼前缀且向后兼容旧 id。"""

from __future__ import annotations

from pydantic import SecretStr

from xsgent.config import (
    ProviderConfig,
    Settings,
    provider_prefix,
    qualify_model,
    resolve_model,
)
from xsgent.model_catalog import model_choices, model_groups


def test_default_provider_keeps_fetched_model_verbatim() -> None:
    settings = Settings(api_key=SecretStr("default-key"), model="long/gpt-6.3-astra")
    route = resolve_model(settings, "long/gpt-6.3-astra")
    assert route.provider.id == "default"
    assert route.model == "long/gpt-6.3-astra"
    assert route.name == "long/gpt-6.3-astra"


def test_named_provider_prefixes_by_name_and_keeps_legacy_id_compatible() -> None:
    ds = ProviderConfig(
        id="key-c9c06195",
        name="DeepSeek",
        base_url="https://api.deepseek.com",
        api_key=SecretStr("sk-ds"),
        models=("deepseek-flash", "deepseek-v4-pro"),
    )
    settings = Settings(api_key=SecretStr("default-key"), model="gpt-5", providers=(ds,))

    assert provider_prefix(ds, settings) == "DeepSeek"
    assert qualify_model(ds, "deepseek-flash", settings) == "DeepSeek/deepseek-flash"

    choices = model_choices(settings)
    assert "DeepSeek/deepseek-flash" in choices
    assert "DeepSeek/deepseek-v4-pro" in choices
    assert "key-c9c06195/deepseek-flash" not in choices

    groups = model_groups(settings)
    ds_group = next(g for g in groups if g.provider.id == "key-c9c06195")
    assert ds_group.models == (
        ("DeepSeek/deepseek-flash", "deepseek-flash"),
        ("DeepSeek/deepseek-v4-pro", "deepseek-v4-pro"),
    )

    # 按名称前缀路由，且向对面发送裸模型名
    r_name = resolve_model(settings, "DeepSeek/deepseek-flash")
    assert r_name.provider.id == "key-c9c06195"
    assert r_name.model == "deepseek-flash"
    assert r_name.name == "DeepSeek/deepseek-flash"

    # 旧会话保存的 key-c9c06195/... 依然能正常路由到同一来源
    r_legacy = resolve_model(settings, "key-c9c06195/deepseek-flash")
    assert r_legacy.provider.id == "key-c9c06195"
    assert r_legacy.model == "deepseek-flash"
    assert r_legacy.name == "DeepSeek/deepseek-flash"


def test_duplicate_provider_names_fallback_to_id_to_avoid_collision() -> None:
    p1 = ProviderConfig(
        id="key-11111111",
        name="DeepSeek",
        base_url="https://api.deepseek.com",
        api_key=SecretStr("sk-1"),
        models=("deepseek-chat",),
    )
    p2 = ProviderConfig(
        id="key-22222222",
        name="DeepSeek",
        base_url="https://api.deepseek.com",
        api_key=SecretStr("sk-2"),
        models=("deepseek-chat",),
    )
    settings = Settings(api_key=SecretStr("default-key"), model="gpt-5", providers=(p1, p2))

    assert provider_prefix(p1, settings) == "key-11111111"
    assert provider_prefix(p2, settings) == "key-22222222"
    assert qualify_model(p1, "deepseek-chat", settings) == "key-11111111/deepseek-chat"
    assert qualify_model(p2, "deepseek-chat", settings) == "key-22222222/deepseek-chat"
