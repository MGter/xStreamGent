"""模型目录：/models 获取、缓存、与 [[model_picker]] 合并，以及 /model 的序号与补全。"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import FakeModelsClient
from pydantic import SecretStr

from xsgent import model_catalog
from xsgent.cli import _format_model_picker, _resolve_model_argument, _slash_candidates
from xsgent.config import ModelOption, Settings
from xsgent.model_catalog import (
    ModelListError,
    cache_age,
    cached_models,
    fetch_models,
    model_choices,
)

_REAL_CLIENT = model_catalog._client  # conftest 会替换成假客户端，这里留住真实的


def _settings(**overrides: Any) -> Settings:
    return Settings(api_key=SecretStr("k"), base_url="http://gw.test/v1", model="m-a", **overrides)


def _serve(monkeypatch: Any, models: list[str] | None) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    def make(settings: Settings, base_url: str, proxy: str | None) -> FakeModelsClient:
        calls.append((base_url, proxy))
        return FakeModelsClient(models)

    monkeypatch.setattr(model_catalog, "_client", make)
    return calls


async def test_fetch_sorts_dedups_and_caches(monkeypatch: Any) -> None:
    calls = _serve(monkeypatch, ["zeta", "Alpha", "zeta", " beta "])
    models = await fetch_models(_settings())
    assert models == ["Alpha", "beta", "zeta"]
    assert calls == [("http://gw.test/v1", None)]
    assert cached_models("http://gw.test/v1/") == models  # 末尾斜杠不影响命中
    age = cache_age("http://gw.test/v1")
    assert age is not None and age < 5
    model_catalog._memory = None  # 模拟重启：从磁盘读回
    assert cached_models("http://gw.test/v1") == models


async def test_fetch_uses_edited_url_and_proxy(monkeypatch: Any) -> None:
    calls = _serve(monkeypatch, ["x"])
    await fetch_models(_settings(), base_url="http://other.test/v1", proxy="http://p:1")
    assert calls == [("http://other.test/v1", "http://p:1")]
    assert cached_models("http://other.test/v1") == ["x"]
    assert cached_models("http://gw.test/v1") == []


async def test_fetch_failure_raises_and_keeps_cache(monkeypatch: Any) -> None:
    _serve(monkeypatch, ["kept"])
    await fetch_models(_settings())
    _serve(monkeypatch, None)
    with pytest.raises(ModelListError):
        await fetch_models(_settings())
    assert cached_models("http://gw.test/v1") == ["kept"]


@pytest.mark.parametrize(
    ("base_url", "proxy"),
    [("http://gw.test/v1", "127.0.0.1:7890"), ("http://gw.test:port/v1", "")],
)
async def test_invalid_url_or_proxy_is_model_list_error(
    monkeypatch: Any, base_url: str, proxy: str
) -> None:
    """设置页里填错代理或地址：报 ModelListError，由界面提示，不让 TUI 退出。"""
    monkeypatch.setattr(model_catalog, "_client", _REAL_CLIENT)
    with pytest.raises(ModelListError, match="不合法"):
        await fetch_models(_settings(), base_url=base_url, proxy=proxy)


async def test_picker_first_then_fetched(monkeypatch: Any) -> None:
    _serve(monkeypatch, ["b", "c", "fast"])
    settings = _settings(model_picker=(ModelOption(model="fast", label="快"),))
    await fetch_models(settings)
    assert model_choices(settings) == ["fast", "b", "c"]
    lines = _format_model_picker(settings, current="b")
    assert lines[0].startswith("  1. 快 [fast]") and lines[1] == "  2. b（当前）"
    assert _resolve_model_argument(settings, "3") == "c"
    assert _resolve_model_argument(settings, "快") == "fast"
    assert _resolve_model_argument(settings, "custom/x") == "custom/x"  # 不在列表也能用
    with pytest.raises(ValueError, match="1-3"):
        _resolve_model_argument(settings, "9")
    assert _slash_candidates("/model ", settings) == ["default", "fast", "b", "c"]
