"""全局测试夹具。"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

# Textual RenderedWidget 在 NO_COLOR/无 TERM 环境下会触发单色过滤器空样式异常。
# 测试统一使用可用的颜色终端，避免 TUI 测试依赖调用者的 shell 环境。
os.environ.pop("NO_COLOR", None)
os.environ["TERM"] = "xterm-256color"

try:
    from hypothesis import settings as _hypothesis_settings

    _hypothesis_settings.register_profile("dev", max_examples=20, deadline=None)
    _hypothesis_settings.register_profile("ci", max_examples=100)
    _hyp_profile = os.environ.get("XSGENT_HYPOTHESIS_PROFILE", "").strip().lower()
    if not _hyp_profile:
        is_ci = os.environ.get("CI", "").strip().lower() in ("1", "true", "yes")
        _hyp_profile = "ci" if is_ci else "dev"
    _hypothesis_settings.load_profile(_hyp_profile)
except ImportError:
    pass


class FakeModelsClient:
    """替代 AsyncOpenAI：models.list() 返回给定的模型；None 表示模拟不联网。"""

    def __init__(self, models: list[str] | None) -> None:
        self._models = models
        self.closed = False
        self.models = self

    def list(self) -> Any:
        from types import SimpleNamespace

        from xsgent.model_catalog import ModelListError

        models = self._models

        async def items() -> Any:
            if models is None:
                raise ModelListError("测试环境不联网")
            for model in models:
                yield SimpleNamespace(id=model)

        return items()

    async def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _isolated_xsgent_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: Any
) -> Iterator[Path]:
    """默认把 XSGENT_HOME 指到临时目录：测试不会把日志、设置写进真实的 ~/.xsgent。

    测试自己再 setenv 会覆盖这里的值。结束时摘掉日志 handler，避免句柄指向已删除的目录。
    """
    home = tmp_path_factory.mktemp("xsgent-home")
    monkeypatch.setenv("XSGENT_HOME", str(home))
    from xsgent.app.audit import temp_lease

    monkeypatch.setattr(temp_lease, "audit_temp_root", lambda: home / "audit-export-leases-v1")
    monkeypatch.delenv("XSGENT_LOG_LEVEL", raising=False)
    # 隔离宿主机代理环境变量，避免本机 Clash/系统代理污染 trust_env 或本地回环测试
    for proxy_var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        monkeypatch.delenv(proxy_var, raising=False)
    # 装了 clangd 的机器上默认工具列表会多出 lsp_*：测试默认关掉，需要的测试自己打开
    monkeypatch.setenv("XSGENT_CLANGD", "off")
    monkeypatch.setenv("XSGENT_PYRIGHT_LANGSERVER", "off")
    monkeypatch.setenv("XSGENT_TS_LANGSERVER", "off")
    monkeypatch.setenv("XSGENT_GOPLS", "off")
    monkeypatch.setenv("XSGENT_RUST_ANALYZER", "off")

    # 不扫描真实主目录里其他 agent 的 skill；需要的测试自己指定目录
    monkeypatch.setattr("xsgent.extensions.features.DEVICE_SKILL_DIRS", ())

    # 设置页、启动预取都会请求 /models：测试里默认不联网，需要的测试用 fake_models_client
    monkeypatch.setattr("xsgent.model_catalog._client", lambda *a, **k: FakeModelsClient(None))

    # TUI 回答结束后默认会请求下一问建议：测试里默认不联网，需要的测试自己替换
    async def no_suggestions(*args: Any, **kwargs: Any) -> list[str]:
        return []

    monkeypatch.setattr("xsgent.agent.suggest.suggest_followups", no_suggestions)
    yield home
    root = logging.getLogger("xsgent")
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()


@pytest.fixture
def fake_models_client(monkeypatch: pytest.MonkeyPatch) -> Any:
    """统一替换 ``xsgent.model_catalog._client``，兼容任意新增关键字参数并记录调用。"""
    from collections.abc import Callable

    from xsgent import model_catalog

    def install(
        models: list[str] | Callable[..., list[str] | None] | None,
    ) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []

        def make(
            settings: Any,
            base_url: str,
            proxy: str | None = None,
            *args: Any,
            **kwargs: Any,
        ) -> FakeModelsClient:
            calls.append(
                {
                    "settings": settings,
                    "base_url": base_url,
                    "proxy": proxy,
                    "args": args,
                    "kwargs": dict(kwargs),
                }
            )
            resolved = models(base_url, proxy, **kwargs) if callable(models) else models
            return FakeModelsClient(resolved)

        monkeypatch.setattr(model_catalog, "_client", make)
        return calls

    return install
