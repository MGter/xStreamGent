"""pytest 测试基础设施卫生检查：代理环境变量隔离、统一模型桩与协议声明同步。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from xsgent.config import Settings
from xsgent.model_catalog import fetch_models


def test_proxy_env_vars_are_isolated_by_default() -> None:
    for var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        assert var not in os.environ


async def test_fake_models_client_fixture_accepts_optional_kwargs(
    fake_models_client: Any,
) -> None:
    calls = fake_models_client(["m-1", "m-2"])
    settings = Settings(api_key=SecretStr("sk-saved"), base_url="http://gw.test/v1")
    models = await fetch_models(
        settings,
        base_url="http://unsaved.test/v1",
        proxy="http://127.0.0.1:7890",
        trust_env=False,
        api_key="sk-unsaved",
    )
    assert models == ["m-1", "m-2"]
    assert len(calls) == 1
    assert calls[0]["base_url"] == "http://unsaved.test/v1"
    assert calls[0]["proxy"] == "http://127.0.0.1:7890"
    assert calls[0]["kwargs"]["trust_env"] is False
    assert calls[0]["kwargs"]["api_key"] == "sk-unsaved"


def test_web_protocol_dts_is_in_sync() -> None:
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "gen_web_protocol_dts.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--check"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
