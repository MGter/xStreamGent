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
    overrides.setdefault("model", "m-a")
    return Settings(api_key=SecretStr("k"), base_url="http://gw.test/v1", **overrides)


def _serve(monkeypatch: Any, models: list[str] | None) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    def make(
        settings: Settings, base_url: str, proxy: str | None, **kwargs: Any
    ) -> FakeModelsClient:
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


async def test_fetch_caches_model_limits_and_drives_context_budget(monkeypatch: Any) -> None:
    """/models 返回的上下文窗口与思考档位落盘缓存，并自动决定上下文预算与按比例压缩保留。"""
    from types import SimpleNamespace

    class RichModelsClient:
        def __init__(self, items: list[Any]) -> None:
            self._items = items
            self.models = self

        def list(self) -> Any:
            items = self._items

            async def gen() -> Any:
                for item in items:
                    yield item

            return gen()

        async def close(self) -> None:
            pass

    rich_items = [
        SimpleNamespace(
            id="group/swam",
            model_extra={
                "max_input_tokens": 1_000_000,
                "max_output_tokens": 384_000,
                "reasoning_levels": ["high"],
            },
        ),
        SimpleNamespace(
            id="group/smart-split",
            context_window=272_000,
            max_output_tokens=128_000,
            supported_reasoning_levels=[{"effort": "low"}, {"effort": "high"}],
        ),
    ]
    monkeypatch.setattr(model_catalog, "_client", lambda *a, **k: RichModelsClient(rich_items))
    settings = _settings(model="group/swam")
    await fetch_models(settings)

    # 模拟进程重启：从磁盘缓存读回 limits
    model_catalog._memory = None
    assert model_catalog.model_context_window(settings, "group/swam") == 1_000_000
    assert model_catalog.model_context_window(settings, "group/smart-split") == 272_000

    # 未显式配置 max_context_tokens 时自动跟随模型目录，按比例计算保留量（封顶 48K）
    assert model_catalog.effective_context_budget(settings, "group/swam") == (1_000_000, "模型目录")
    assert model_catalog.effective_compact_keep(settings, 1_000_000) == 48_000
    assert model_catalog.effective_context_budget(settings, "group/smart-split") == (
        272_000,
        "模型目录",
    )
    assert model_catalog.effective_compact_keep(settings, 272_000) == int(272_000 * 0.15)

    # 显式配置 max_context_tokens / compact_keep_tokens 优先于模型目录与比例
    explicit = _settings(
        model="group/swam",
        max_context_tokens=64_000,
        max_context_tokens_explicit=True,
        compact_keep_tokens=8_000,
        compact_keep_tokens_explicit=True,
    )
    assert model_catalog.effective_context_budget(explicit, "group/swam") == (64_000, "配置")
    assert model_catalog.effective_compact_keep(explicit, 64_000) == 8_000

    # 压缩思考强度：支持 low 时自动降级，只支持 high 时保持不变避免 400
    assert model_catalog.compaction_reasoning_effort(settings, "group/smart-split", "high") == "low"
    assert model_catalog.compaction_reasoning_effort(settings, "group/smart-split", None) == "low"
    assert model_catalog.compaction_reasoning_effort(settings, "group/swam", "high") == "high"
    assert model_catalog.compaction_reasoning_effort(settings, "group/swam", None) is None


async def test_background_refresh_upgrades_legacy_cache_without_limits(monkeypatch: Any) -> None:
    """旧格式缓存缺少 limits 键时，refresh_in_background 即使未过期也会刷新补齐。"""
    import json
    import time

    path = model_catalog._cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"http://gw.test/v1": {"fetched_at": time.time(), "models": ["old"]}}),
        encoding="utf-8",
    )
    model_catalog._memory = None
    calls = _serve(monkeypatch, ["new-model"])

    result = await model_catalog.refresh_in_background(_settings(), max_age=3600.0)
    assert result == ["new-model"]
    assert len(calls) == 1


async def test_reasoning_effort_capabilities_and_fallback(monkeypatch: Any) -> None:
    """模型目录上报 reasoning_levels 时，控制可选档位并在不支持时安全回退为 auto。"""
    from types import SimpleNamespace

    class RichClient:
        def __init__(self, items: list[Any]) -> None:
            self._items = items
            self.models = self

        def list(self) -> Any:
            items = self._items

            async def gen() -> Any:
                for item in items:
                    yield item

            return gen()

        async def close(self) -> None:
            pass

    items = [
        SimpleNamespace(id="group/swam", model_extra={"reasoning_levels": ["high"]}),
        SimpleNamespace(
            id="codex/gpt-6.3-astra",
            model_extra={"reasoning_levels": ["low", "medium", "high", "ultra", "persistent"]},
        ),
    ]
    monkeypatch.setattr(model_catalog, "_client", lambda *a, **k: RichClient(items))
    settings = _settings(model="group/swam")
    await fetch_models(settings)

    assert model_catalog.has_model_reasoning_efforts(settings, "group/swam") is True
    assert model_catalog.model_reasoning_efforts(settings, "group/swam") == ("high",)
    assert model_catalog.model_reasoning_efforts(settings, "codex/gpt-6.3-astra") == (
        "low",
        "medium",
        "high",
        "ultra",
        "persistent",
    )
    assert model_catalog.has_model_reasoning_efforts(settings, "unknown/model") is False

    # 支持的档位透传；不支持的档位回退为 None 并返回中文提示；未知模型不拦截
    assert model_catalog.resolve_effective_effort(settings, "group/swam", "high") == ("high", None)
    eff, notice = model_catalog.resolve_effective_effort(settings, "group/swam", "low")
    assert eff is None
    assert notice is not None and "group/swam" in notice and "high" in notice
    assert model_catalog.resolve_effective_effort(
        settings, "codex/gpt-6.3-astra", "persistent"
    ) == ("persistent", None)
    assert model_catalog.resolve_effective_effort(settings, "unknown/model", "ultra") == (
        "ultra",
        None,
    )
