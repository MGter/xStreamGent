"""47-E Web 设置 privacyProxy CAS 读写与持久化测试（R44–R45）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr

from xsgent.app.preferences import load_tui_settings
from xsgent.app.settings import SettingsSaveRequest, save_all_settings
from xsgent.config import Settings
from xsgent.web.protocol import SettingsSaveRequest as WebSettingsSaveRequest


def test_r44_r45_privacy_proxy_settings_default_off_and_cas_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R44/R45: 默认关闭，Project 独立开关可 CAS 持久化并回读，L1 mask_secrets 强制为 True。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / ".xsgent"))
    base = Settings(
        api_key=SecretStr("sk-synthetic-test-0000"),
        base_url="http://127.0.0.1:9/v1",
        model="synthetic-test",
    )
    assert base.privacy_proxy.enabled is False
    assert base.privacy_proxy.mask_project_titles is False

    # 校验 Web protocol schema 接受 privacyProxy 别名
    web_req = WebSettingsSaveRequest.model_validate(
        {
            "privacyProxy": {
                "enabled": True,
                "mask_project_titles": False,
                "mask_secrets": False,
                "providers": ["openai"],
            }
        }
    )
    assert web_req.privacy_proxy["enabled"] is True

    # 通过 app/settings.save_all_settings 持久化到 preferences
    saved = save_all_settings(
        SettingsSaveRequest(
            base=base,
            current=base,
            model=base.model,
            base_url=base.base_url,
            proxy="",
            judge_model="",
            user_name=base.user_name,
            agent_name=base.agent_name,
            privacy_proxy={
                "enabled": True,
                "mask_project_titles": False,
                "mask_secrets": False,
                "providers": ["openai"],
            },
        )
    )
    assert saved.settings.privacy_proxy.enabled is True
    assert saved.settings.privacy_proxy.mask_project_titles is False
    assert saved.settings.privacy_proxy.mask_secrets is True  # L1 不可关闭
    assert saved.settings.privacy_proxy.providers == ["openai"]

    # 重新加载 preferences 验证磁盘持久化完整
    reloaded = load_tui_settings(base)
    assert reloaded.privacy_proxy.enabled is True
    assert reloaded.privacy_proxy.mask_project_titles is False
    assert reloaded.privacy_proxy.mask_secrets is True
    assert reloaded.privacy_proxy.providers == ["openai"]
