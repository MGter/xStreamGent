"""全局身份设定：显示名称（identity.json）与人设文件（SOUL.md / USER.md），都放在 ~/.xsgent/。

- identity.json：设置界面或 /name 保存的用户名 / 助手名，优先级高于 config.toml、低于环境变量。
- SOUL.md：助手的人设、语气与行事偏好。
- USER.md：关于用户的信息（称呼、背景、习惯）。

两个 Markdown 文件每轮都重新读取并拼进系统提示词，改完下一次请求就生效。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING

from xsgent.paths import AGENT_NAME_ENV, USER_NAME_ENV, xsgent_home

if TYPE_CHECKING:
    from xsgent.config import Settings

MAX_PERSONA_CHARS = 8000  # 单个人设文件注入提示词的上限，防止误放大文件撑爆上下文
IDENTITY_KEYS = ("user_name", "agent_name")
_IDENTITY_ENV = {"user_name": USER_NAME_ENV, "agent_name": AGENT_NAME_ENV}


def identity_path() -> Path:
    return xsgent_home() / "identity.json"


def soul_path() -> Path:
    return xsgent_home() / "SOUL.md"


def user_profile_path() -> Path:
    return xsgent_home() / "USER.md"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(text)
            stream.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def load_identity() -> dict[str, str]:
    """读取 identity.json 里的名称；文件缺失或损坏时返回空字典。"""
    try:
        data = json.loads(identity_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k in IDENTITY_KEYS if isinstance(v := data.get(k), str) and v.strip()}


def save_identity(*, user_name: str, agent_name: str) -> None:
    payload = {"user_name": user_name, "agent_name": agent_name}
    _atomic_write(identity_path(), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def update_identity(key: str, name: str) -> None:
    """只改 identity.json 里的一个名称（/name 用），另一个保持原样，不把会话临时名带进去。"""
    payload = {**load_identity(), key: name}
    _atomic_write(identity_path(), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def identity_env_override(key: str) -> str | None:
    """返回压过 identity.json 的环境变量名；没有设置时返回 None。"""
    return next((name for name in _IDENTITY_ENV[key] if os.environ.get(name)), None)


def with_saved_identity(settings: Settings) -> Settings:
    """把 identity.json 的名称并入运行中的配置；环境变量指定的名称仍然优先。"""
    names = {k: v for k, v in load_identity().items() if identity_env_override(k) is None}
    return settings.model_copy(update=names)


def read_text(path: Path) -> str:
    """读取人设文件全文（给设置界面编辑用）；不存在返回空串。"""
    try:
        return path.read_text(encoding="utf8")
    except (OSError, UnicodeDecodeError):
        return ""


def write_text(path: Path, text: str) -> None:
    """保存人设文件；内容为空时删除文件，等于不设置。"""
    if text.strip():
        _atomic_write(path, text if text.endswith("\n") else text + "\n")
    else:
        path.unlink(missing_ok=True)


def _section(title: str, path: Path) -> str | None:
    text = read_text(path).strip()
    if not text:
        return None
    if len(text) > MAX_PERSONA_CHARS:
        text = text[:MAX_PERSONA_CHARS] + "\n…（已截断）"
    return f"## {title} ({path.name})\n{text}"


def persona_prompt_note() -> str | None:
    """把 SOUL.md / USER.md 拼成系统提示词的一段；都没有时返回 None。"""
    sections = [
        s
        for s in (
            _section("Your persona", soul_path()),
            _section("About the user", user_profile_path()),
        )
        if s
    ]
    if not sections:
        return None
    return (
        "\n\n# Persona\n"
        "The following was written by the user to shape who you are and how you work with them. "
        "Follow it unless it conflicts with safety rules or the permission settings.\n\n"
        + "\n\n".join(sections)
    )
