"""全局身份设定：显示名称（identity.json）与人设文件（SOUL.md / USER.md），都放在 ~/.xsgent/。

- identity.json：设置界面或 /name 保存的用户名 / 助手名，优先级高于 config.toml、低于环境变量。
- SOUL.md：助手的人设、语气与行事偏好。
- USER.md：关于用户的信息（称呼、背景、习惯）。

两个 Markdown 文件首轮冻结进系统提示词，本地主会话后续按指纹检查变更。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING

from xsgent.attachments import sniff_image_media_type
from xsgent.paths import AGENT_NAME_ENV, USER_NAME_ENV, xsgent_home

if TYPE_CHECKING:
    from xsgent.config import Settings

MAX_PERSONA_CHARS = 8000  # 单个人设文件注入提示词的上限，防止误放大文件撑爆上下文
IDENTITY_KEYS = ("user_name", "agent_name")
_IDENTITY_ENV = {"user_name": USER_NAME_ENV, "agent_name": AGENT_NAME_ENV}

AVATAR_ROLES = ("user", "agent")
MAX_AVATAR_BYTES = 2 * 1024 * 1024  # 单张头像上限 2 MB
_AVATAR_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
_AVATAR_MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_MEDIA_TYPE_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def identity_path() -> Path:
    return xsgent_home() / "identity.json"


def soul_path() -> Path:
    return xsgent_home() / "SOUL.md"


def user_profile_path() -> Path:
    return xsgent_home() / "USER.md"


def stat_persona_files(home: Path | None = None) -> tuple[tuple[str, int, int], ...]:
    """仅 stat SOUL.md 与 USER.md，返回确定性轻量指纹。"""
    root = home if home is not None else xsgent_home()
    entries: list[tuple[str, int, int]] = []
    for path in (root / "SOUL.md", root / "USER.md"):
        try:
            stat = path.stat()
            if S_ISREG(stat.st_mode):
                entries.append((str(path.resolve()), stat.st_mtime_ns, stat.st_size))
        except (OSError, RuntimeError):
            continue
    return tuple(entries)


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


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="wb", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _validate_avatar_role(role: str) -> str:
    if role not in AVATAR_ROLES:
        raise ValueError(f"非法的头像角色：{role}（仅支持 user / agent）")
    return role


def avatars_dir() -> Path:
    """头像文件目录（``~/.xsgent/avatars``）。"""
    return xsgent_home() / "avatars"


def avatar_file(role: str) -> tuple[Path, str] | None:
    """查找指定角色已保存的头像文件，返回 ``(路径, media_type)`` 或 None。"""
    _validate_avatar_role(role)
    directory = avatars_dir()
    for ext in _AVATAR_EXTENSIONS:
        candidate = directory / f"{role}{ext}"
        if candidate.is_file():
            return candidate, _AVATAR_MEDIA_TYPES[ext]
    return None


def _avatar_url(role: str) -> str | None:
    found = avatar_file(role)
    if found is None:
        return None
    try:
        mtime_ns = found[0].stat().st_mtime_ns
    except OSError:
        return None
    return f"/api/avatar/{role}?v={mtime_ns}"


def avatar_urls() -> dict[str, str | None]:
    """返回用户与助手头像的带版本 URL 字典。"""
    return {role: _avatar_url(role) for role in AVATAR_ROLES}


def save_avatar(role: str, raw: bytes, declared_type: str | None = None) -> str:
    """校验并原子保存指定角色头像，清理同角色旧扩展名文件，返回带版本 URL。"""
    _validate_avatar_role(role)
    if not raw:
        raise ValueError("头像内容为空")
    if len(raw) > MAX_AVATAR_BYTES:
        raise ValueError(f"头像过大，单张上限 {MAX_AVATAR_BYTES // (1024 * 1024)} MB")
    media_type = sniff_image_media_type(raw)
    if media_type is None:
        label = declared_type or "未知"
        raise ValueError(f"不支持的头像图片格式：{label}（仅支持 PNG / JPEG / GIF / WebP）")
    ext = _MEDIA_TYPE_TO_EXT[media_type]
    directory = avatars_dir()
    target = directory / f"{role}{ext}"
    _atomic_write_bytes(target, raw)
    for other_ext in _AVATAR_EXTENSIONS:
        if other_ext != ext:
            (directory / f"{role}{other_ext}").unlink(missing_ok=True)
    return f"/api/avatar/{role}?v={target.stat().st_mtime_ns}"


def delete_avatar(role: str) -> None:
    """删除指定角色所有扩展名的头像文件。"""
    _validate_avatar_role(role)
    directory = avatars_dir()
    for ext in _AVATAR_EXTENSIONS:
        (directory / f"{role}{ext}").unlink(missing_ok=True)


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
