"""全局身份设定：identity.json 名称优先级与 SOUL.md / USER.md 注入系统提示词。"""

from __future__ import annotations

from pathlib import Path

import pytest

from xsgent import persona
from xsgent.agent.permissions import PermissionState
from xsgent.config import load_settings
from xsgent.prompt import build_system_prompt


def _config(tmp_path: Path, body: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text('api_key = "k"\n' + body, encoding="utf8")
    return path


def test_identity_overrides_config_but_not_env(tmp_path: Path) -> None:
    path = _config(tmp_path, 'user_name = "from-config"\n')
    assert load_settings(env={}, path=path).user_name == "from-config"

    persona.save_identity(user_name="MGter", agent_name="Bot")
    settings = load_settings(env={}, path=path)
    assert (settings.user_name, settings.agent_name) == ("MGter", "Bot")
    assert load_settings(env={"XSGENT_USER_NAME": "env"}, path=path).user_name == "env"


def test_update_identity_keeps_other_name_and_env_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    persona.save_identity(user_name="old", agent_name="Bot")
    persona.update_identity("user_name", "MGter")
    assert persona.load_identity() == {"user_name": "MGter", "agent_name": "Bot"}

    settings = load_settings(env={}, path=_config(tmp_path)).model_copy(update={"user_name": "env"})
    assert persona.with_saved_identity(settings).user_name == "MGter"
    monkeypatch.setenv("XSGENT_USER_NAME", "env")
    assert persona.identity_env_override("user_name") == "XSGENT_USER_NAME"
    assert persona.with_saved_identity(settings).user_name == "env"


def test_broken_identity_file_is_ignored(tmp_path: Path) -> None:
    persona.identity_path().parent.mkdir(parents=True, exist_ok=True)
    persona.identity_path().write_text("[1, 2", encoding="utf8")
    assert load_settings(env={}, path=_config(tmp_path)).user_name == "user"


def test_persona_files_injected_into_prompt() -> None:
    assert persona.persona_prompt_note() is None
    persona.write_text(persona.soul_path(), "Speak Chinese.")
    persona.write_text(persona.user_profile_path(), "I am MGter.")
    note = persona.persona_prompt_note()
    assert note is not None and "Speak Chinese." in note and "I am MGter." in note
    prompt = build_system_prompt(PermissionState(), user_name="MGter", persona_note=note)
    assert "display name is MGter" in prompt and "I am MGter." in prompt

    persona.write_text(persona.soul_path(), "  \n")  # 清空即删除
    assert not persona.soul_path().exists()
    assert "Speak Chinese." not in (persona.persona_prompt_note() or "")


def test_persona_note_truncates_large_files() -> None:
    persona.write_text(persona.user_profile_path(), "x" * (persona.MAX_PERSONA_CHARS + 50))
    note = persona.persona_prompt_note() or ""
    assert "已截断" in note and note.count("x") == persona.MAX_PERSONA_CHARS
