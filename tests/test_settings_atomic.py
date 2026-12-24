"""统一原子设置保存服务与名称优先级的测试（对照 0008 S3）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent import persona
from xsgent.app.settings import SettingsSaveRequest, save_all_settings
from xsgent.app.view.keymap import DEFAULT_KEYS, load_keymap
from xsgent.config import Settings, load_settings
from xsgent.extensions import features as feat


def _base_settings() -> Settings:
    return Settings(
        api_key=SecretStr("sk-test"),
        base_url="https://api.openai.com/v1",
        model="gpt-4o-mini",
    )


def _snapshot_home(home: Path) -> dict[str, bytes]:
    if not home.exists():
        return {}
    return {
        p.relative_to(home).as_posix(): p.read_bytes()
        for p in sorted(home.rglob("*"))
        if p.is_file()
    }


def _valid_request(base: Settings, **overrides: Any) -> SettingsSaveRequest:
    kwargs: dict[str, Any] = {
        "base": base,
        "model": "gpt-4o",
        "base_url": "https://example.com/v1",
        "proxy": "",
        "judge_model": "",
        "user_name": "Alice",
        "agent_name": "Jarvis",
        "api": "openai-chat",
        "reasoning_effort": "high",
        "suggest_next": True,
        "suggest_count": 4,
        "animate_status": False,
        "experts": [
            feat.ExpertConfig(name="reviewer", title="审阅", description="负责代码审阅")
        ],
        "hooks": [
            feat.HookConfig(name="guard", event="pre_tool", command="echo ok", enabled=True)
        ],
        "keys": {**DEFAULT_KEYS, "maximize": "ctrl+g"},
        "disabled_skills": {"alpha"},
        "soul": "冷静直接。",
        "user_profile": "称呼我 Alice。",
    }
    kwargs.update(overrides)
    return SettingsSaveRequest(**kwargs)


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        ("坏 keymap（单字符键）", {"keys": {**DEFAULT_KEYS, "maximize": "x"}}),
        ("坏 hook（启用但无命令）", {"hooks": [{"name": "bad", "enabled": True, "command": ""}]}),
        (
            "坏 expert（重复名字）",
            {
                "experts": [
                    {"name": "dup", "title": "A", "description": "a"},
                    {"name": "dup", "title": "B", "description": "b"},
                ]
            },
        ),
        ("非法 base_url", {"base_url": "ftp://invalid.example.com"}),
        ("非法 suggest_count（超范围）", {"suggest_count": 99}),
        ("非法 suggest_count（布尔值）", {"suggest_count": True}),
    ],
)
def test_save_all_settings_writes_nothing_on_validation_error(
    _isolated_xsgent_home: Path,
    label: str,
    overrides: dict[str, Any],
) -> None:
    """任一字段校验失败时，磁盘上所有设置文件都保持未创建/未修改。"""
    del label
    before = _snapshot_home(_isolated_xsgent_home)
    with pytest.raises(ValueError):
        save_all_settings(_valid_request(_base_settings(), **overrides))
    after = _snapshot_home(_isolated_xsgent_home)
    assert after == before
    for filename in (
        "tui-settings.json",
        "tui-keys.json",
        "experts.json",
        "hooks.json",
        "skills.json",
        "identity.json",
        "SOUL.md",
        "USER.md",
        "providers.json",
    ):
        assert not (_isolated_xsgent_home / filename).exists()


def test_save_all_settings_persists_all_files_on_success(
    _isolated_xsgent_home: Path,
) -> None:
    """全部校验通过后，所有目标文件均成功原子落盘。"""
    base = _base_settings()
    result = save_all_settings(_valid_request(base))

    assert result.settings.model == "gpt-4o"
    assert result.settings.user_name == "Alice"
    assert result.settings.agent_name == "Jarvis"
    assert result.settings.suggest_count == 4
    assert result.names_changed is True
    assert result.keys["maximize"] == "ctrl+g"

    assert (_isolated_xsgent_home / "tui-settings.json").exists()
    assert (_isolated_xsgent_home / "tui-keys.json").exists()
    assert (_isolated_xsgent_home / "experts.json").exists()
    assert (_isolated_xsgent_home / "hooks.json").exists()
    assert (_isolated_xsgent_home / "skills.json").exists()
    assert (_isolated_xsgent_home / "identity.json").exists()
    assert (_isolated_xsgent_home / "SOUL.md").read_text(encoding="utf8").strip() == "冷静直接。"
    assert (
        (_isolated_xsgent_home / "USER.md").read_text(encoding="utf8").strip() == "称呼我 Alice。"
    )
    assert load_keymap()["maximize"] == "ctrl+g"
    assert persona.load_identity() == {"user_name": "Alice", "agent_name": "Jarvis"}


def test_display_name_precedence(_isolated_xsgent_home: Path) -> None:
    """名称优先级：env > identity.json > config.toml > default。"""
    cfg_path = _isolated_xsgent_home / "config.toml"
    base_env = {"XSGENT_API_KEY": "sk-test"}

    # 1. 默认值
    s_default = load_settings(env=base_env, path=cfg_path)
    assert s_default.agent_name == "xSgent"
    assert s_default.user_name == "user"

    # 2. config.toml 覆盖默认值
    cfg_path.write_text('agent_name = "CfgBot"\nuser_name = "CfgUser"\n', encoding="utf8")
    s_cfg = load_settings(env=base_env, path=cfg_path)
    assert s_cfg.agent_name == "CfgBot"
    assert s_cfg.user_name == "CfgUser"

    # 3. identity.json 覆盖 config.toml
    persona.save_identity(user_name="IdUser", agent_name="IdBot")
    s_id = load_settings(env=base_env, path=cfg_path)
    assert s_id.agent_name == "IdBot"
    assert s_id.user_name == "IdUser"

    # 4. 环境变量覆盖 identity.json
    s_env = load_settings(
        env={**base_env, "XSGENT_AGENT_NAME": "EnvBot", "XSGENT_USER_NAME": "EnvUser"},
        path=cfg_path,
    )
    assert s_env.agent_name == "EnvBot"
    assert s_env.user_name == "EnvUser"
