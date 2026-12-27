"""全局测试夹具。"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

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
    monkeypatch.delenv("XSGENT_LOG_LEVEL", raising=False)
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
