"""Web 外观预设 Schema、目录发现、受控资产读取及原子包事务（0041 41-B–D）。"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import os
import re
import secrets
import shutil
import stat
import struct
import time
import zipfile
import zlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.storage.locks import hold_io_lock
from xsgent.attachments import probe_image_size, sniff_image_media_type
from xsgent.config import xsgent_home

PresetKind = Literal["skin", "avatars"]
PresetOrigin = Literal["builtin", "user"]
SkinMode = Literal["dark", "light"]
SkinVariant = Literal["standard", "comic"]

PRESET_SCHEMA_VERSION = 1
DEFAULT_PRESET_ORDER = 1000

MAX_MANIFEST_BYTES = 64 * 1024
MAX_AVATAR_IMAGE_BYTES = 2 * 1024 * 1024
MAX_AVATAR_IMAGE_DIM = 2048
MAX_AVATAR_IMAGE_PIXELS = 4_194_304
MAX_AVATAR_ITEMS_PER_GROUP = 128
MAX_PACK_IMAGE_BYTES = 24 * 1024 * 1024
MAX_CATALOG_IMAGE_BYTES = 256 * 1024 * 1024
MAX_DIRECTORY_ENTRIES = 512
MAX_PACKS_PER_KIND = 128
MAX_WARNINGS = 64
MAX_WARNING_MESSAGE_CHARS = 240
MAX_IMPORT_ZIP_BYTES = 16 * 1024 * 1024
MAX_IMPORT_UNPACKED_BYTES = 24 * 1024 * 1024
MAX_ZIP_COMPRESSION_RATIO = 100
MAX_ZIP_DIRECTORY_BYTES = 128 * 1024
PRESET_LOCK_TIMEOUT_SECONDS = 5.0
MAX_USER_PRESETS_TOTAL_BYTES = 256 * 1024 * 1024

STATIC_DIR = Path(__file__).resolve().parent / "static"

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
AVATAR_FILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\.(png|jpg|jpeg|webp|svg)$")

WINDOWS_DEVICE_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)

LEGACY_SKIN_ALIASES: dict[str, str] = {
    "obsidian": "nebula",
    "forest": "jade",
    "charcoal": "dusk",
    "twilight": "amethyst",
    "oat": "prism",
    "celadon": "prism",
}

BUILTIN_SKIN_IDS = frozenset({"nebula", "aurora", "dusk", "jade", "amethyst", "p5r", "prism"})
RESERVED_SKIN_IDS = BUILTIN_SKIN_IDS | frozenset(LEGACY_SKIN_ALIASES) | {"dark", "light"}
BUILTIN_AVATAR_IDS = frozenset({"p5r", "ai-girls", "ai-girls-q", "plush", "github"})

SKIN_MODES = frozenset({"dark", "light"})
SKIN_VARIANTS = frozenset({"standard", "comic"})

COMMON_MANIFEST_KEYS = frozenset(
    {
        "schemaVersion",
        "kind",
        "id",
        "name",
        "description",
        "version",
        "author",
        "license",
        "order",
    }
)
SKIN_MANIFEST_KEYS = COMMON_MANIFEST_KEYS | frozenset({"mode", "variant", "swatches", "tokens"})
AVATAR_MANIFEST_KEYS = COMMON_MANIFEST_KEYS | frozenset({"items"})
AVATAR_ITEM_KEYS = frozenset({"id", "label", "file"})

COLOR_TOKEN_KEYS = frozenset(
    {
        "bg",
        "sidebar",
        "surface",
        "card-inner",
        "boost",
        "raised",
        "inset",
        "fg",
        "dim",
        "primary",
        "on-primary",
        "accent",
        "blue",
        "purple",
        "avatar-bg-user",
        "bubble-assistant-bg",
        "bubble-user-bg",
        "bubble-user-fg",
        "line",
        "line-soft",
        "surface-2",
        "git-lane-0",
        "git-lane-1",
        "git-lane-2",
        "git-lane-3",
        "git-lane-4",
        "git-lane-5",
        "git-lane-6",
        "git-lane-7",
    }
)
RADIUS_TOKEN_KEYS = frozenset(
    {
        "radius-xs",
        "radius",
        "radius-md",
        "radius-card",
        "radius-lg",
    }
)
ALLOWED_TOKEN_KEYS = COLOR_TOKEN_KEYS | RADIUS_TOKEN_KEYS
OPAQUE_COLOR_KEYS = frozenset(
    {
        "bg",
        "fg",
        "dim",
        "primary",
        "on-primary",
        "accent",
        "blue",
        "purple",
        "bubble-user-fg",
    }
)

_EXT_TO_USER_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_DEFAULT_SWATCHES_BY_MODE: dict[str, tuple[str, ...]] = {
    "dark": ("#0b0c10", "#22d3ee", "#6366f1"),
    "light": ("#fafafa", "#0ea5e9", "#8b5cf6"),
}


class PresetError(ValueError):
    """外观预设操作错误基类，携带受控 HTTP 状态码与错误码。"""

    status_code: int = 400
    code: str = "preset_error"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.field = field
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code


class PresetValidationError(PresetError):
    """预设包 manifest 或资产不符合 v1 契约。"""

    status_code = 400
    code = "invalid_preset"


class PresetConflictError(PresetError):
    """目标预设 ID 已存在，拒绝静默覆盖。"""

    status_code = 409
    code = "preset_exists"


class PresetForbiddenError(PresetError):
    """试图修改或删除受保护的内置预设。"""

    status_code = 403
    code = "preset_forbidden"


class PresetNotFoundError(PresetError):
    """找不到目标预设包。"""

    status_code = 404
    code = "preset_not_found"


class PresetPayloadTooLargeError(PresetError):
    """上传体积、解压体积或用户预设总存储配额超出上限。"""

    status_code = 413
    code = "preset_too_large"


class PresetUnsupportedMediaTypeError(PresetError):
    """上传格式不是受支持的 JSON 或 ZIP。"""

    status_code = 415
    code = "unsupported_media_type"


@dataclass(frozen=True)
class PresetMutationResult:
    """预设导入或删除事务成功结果。"""

    kind: PresetKind
    id: str
    revision: str


@dataclass(frozen=True)
class PresetWarning:
    """扫描损坏或非法包时生成的受限诊断信息（不暴露本机绝对路径）。"""

    kind: PresetKind
    origin: PresetOrigin
    id: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "origin": self.origin,
            "id": self.id.encode("utf-8", "replace").decode("utf-8"),
            "message": self.message[:MAX_WARNING_MESSAGE_CHARS]
            .encode("utf-8", "replace")
            .decode("utf-8"),
        }


@dataclass(frozen=True)
class SkinPreset:
    """已校验的皮肤预设投影。"""

    id: str
    name: str
    description: str
    mode: SkinMode
    variant: SkinVariant
    order: int
    swatches: tuple[str, ...]
    tokens: dict[str, str | int | float]
    origin: PresetOrigin
    version: str | None = None
    author: str | None = None
    license: str | None = None
    digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schemaVersion": PRESET_SCHEMA_VERSION,
            "kind": "skin",
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "mode": self.mode,
            "variant": self.variant,
            "order": self.order,
            "swatches": list(self.swatches),
            "tokens": dict(self.tokens),
            "origin": self.origin,
            "deletable": self.origin == "user",
        }
        if self.version is not None:
            payload["version"] = self.version
        if self.author is not None:
            payload["author"] = self.author
        if self.license is not None:
            payload["license"] = self.license
        return payload


@dataclass(frozen=True)
class AvatarPresetItem:
    """已校验的单个头像预设项。"""

    id: str
    label: str
    file: str
    media_type: str
    digest: str

    def to_dict(self, *, group_id: str, origin: PresetOrigin) -> dict[str, str]:
        if origin == "builtin":
            asset_url = f"/static/avatars/{group_id}/{self.file}"
        else:
            asset_url = f"/api/presets/avatars/{group_id}/{self.id}?v={self.digest}"
        return {
            "id": self.id,
            "label": self.label,
            "assetUrl": asset_url,
        }


@dataclass(frozen=True)
class AvatarGroupPreset:
    """已校验的头像组预设投影。"""

    id: str
    name: str
    description: str
    order: int
    items: tuple[AvatarPresetItem, ...]
    origin: PresetOrigin
    version: str | None = None
    author: str | None = None
    license: str | None = None
    digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schemaVersion": PRESET_SCHEMA_VERSION,
            "kind": "avatars",
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "order": self.order,
            "origin": self.origin,
            "deletable": self.origin == "user",
            "items": [item.to_dict(group_id=self.id, origin=self.origin) for item in self.items],
        }
        if self.version is not None:
            payload["version"] = self.version
        if self.author is not None:
            payload["author"] = self.author
        if self.license is not None:
            payload["license"] = self.license
        return payload


@dataclass(frozen=True)
class PresetCatalog:
    """预设目录快照：文件系统唯一真源的只读投影。"""

    revision: str
    skins: tuple[SkinPreset, ...]
    avatar_groups: tuple[AvatarGroupPreset, ...]
    warnings: tuple[PresetWarning, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": PRESET_SCHEMA_VERSION,
            "revision": self.revision,
            "skins": [skin.to_dict() for skin in self.skins],
            "avatarGroups": [group.to_dict() for group in self.avatar_groups],
            "warnings": [warning.to_dict() for warning in self.warnings[:MAX_WARNINGS]],
        }


def default_builtin_presets_root() -> Path:
    """返回内置预设根目录（static/）。"""
    return STATIC_DIR


def default_user_presets_root() -> Path:
    """返回用户预设根目录（XSGENT_HOME/presets）。"""
    return xsgent_home() / "presets"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return isinstance(value, int) or math.isfinite(value)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 or 0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def validate_preset_id(raw: Any, *, field: str = "id") -> str:
    """校验预设或条目 ID：小写 ASCII 字母数字与 -/_，拒绝 Windows 保留设备名。"""
    if not isinstance(raw, str) or not ID_RE.fullmatch(raw):
        raise PresetValidationError("ID 必须匹配 ^[a-z0-9][a-z0-9_-]{0,47}$", field=field)
    if raw.lower() in WINDOWS_DEVICE_NAMES:
        raise PresetValidationError(f"ID 不能使用系统保留名：{raw}", field=field)
    return raw


def _validate_text(
    raw: Any,
    *,
    field: str,
    min_len: int,
    max_len: int,
) -> str:
    if not isinstance(raw, str):
        raise PresetValidationError(f"{field} 必须是字符串", field=field)
    if _has_control_chars(raw):
        raise PresetValidationError(f"{field} 不能包含控制字符", field=field)
    trimmed = raw.strip()
    if len(trimmed) < min_len or len(trimmed) > max_len:
        raise PresetValidationError(
            f"{field} 长度必须在 {min_len}–{max_len} 字符之间",
            field=field,
        )
    return trimmed


def _validate_optional_text(raw: Any, *, field: str, max_len: int) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise PresetValidationError(f"{field} 必须是字符串", field=field)
    if _has_control_chars(raw):
        raise PresetValidationError(f"{field} 不能包含控制字符", field=field)
    trimmed = raw.strip()
    if len(trimmed) > max_len:
        raise PresetValidationError(f"{field} 长度不能超过 {max_len} 字符", field=field)
    return trimmed or None


def _validate_hex_color(raw: Any, *, field: str) -> str:
    if not isinstance(raw, str) or not HEX_COLOR_RE.fullmatch(raw):
        raise PresetValidationError(f"{field} 必须是 6 位十六进制颜色 #RRGGBB", field=field)
    return raw.lower()


def _validate_color_token(raw: Any, *, field: str) -> str:
    if isinstance(raw, str):
        return _validate_hex_color(raw, field=field)
    if isinstance(raw, Mapping):
        unknown = set(raw.keys()) - {"rgb", "alpha"}
        if unknown or "rgb" not in raw or "alpha" not in raw:
            raise PresetValidationError(
                f"{field} 的结构化颜色只能包含 rgb 与 alpha",
                field=field,
            )
        rgb = raw["rgb"]
        if (
            not isinstance(rgb, list)
            or len(rgb) != 3
            or not all(_is_int(v) and 0 <= v <= 255 for v in rgb)
        ):
            raise PresetValidationError(f"{field}.rgb 必须是 3 个 0–255 的整数", field=field)
        alpha = raw["alpha"]
        if not _is_number(alpha) or not (0 <= alpha <= 1):
            raise PresetValidationError(f"{field}.alpha 必须是 0–1 之间的有限数值", field=field)
        alpha_str = f"{float(alpha):.4f}".rstrip("0").rstrip(".") or "0"
        return f"rgba({rgb[0]}, {rgb[1]}, {rgb[2]}, {alpha_str})"
    raise PresetValidationError(f"{field} 必须是 #RRGGBB 或 {{rgb, alpha}} 对象", field=field)


def _validate_tokens(raw: Any) -> dict[str, str | int | float]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise PresetValidationError("tokens 必须是 JSON 对象", field="tokens")
    result: dict[str, str | int | float] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or key not in ALLOWED_TOKEN_KEYS:
            raise PresetValidationError(f"不支持的 token 键：{key!r}", field=f"tokens.{key}")
        if key in COLOR_TOKEN_KEYS:
            if key in OPAQUE_COLOR_KEYS and not isinstance(value, str):
                raise PresetValidationError(f"tokens.{key} 必须为不透明颜色", field=f"tokens.{key}")
            result[key] = _validate_color_token(value, field=f"tokens.{key}")
        else:
            if not _is_number(value) or not (0 <= value <= 24):
                raise PresetValidationError(
                    f"tokens.{key} 必须是 0–24 之间的有限数值",
                    field=f"tokens.{key}",
                )
            num = float(value)
            result[key] = int(num) if num.is_integer() else round(num, 2)
    return result


def _rgb(value: str, background: tuple[float, float, float]) -> tuple[float, float, float]:
    if value.startswith("#"):
        return (float(int(value[1:3], 16)), float(int(value[3:5], 16)), float(int(value[5:7], 16)))
    r, g, b, alpha = map(float, value[5:-1].split(","))
    return (
        alpha * r + (1 - alpha) * background[0],
        alpha * g + (1 - alpha) * background[1],
        alpha * b + (1 - alpha) * background[2],
    )


def _contrast(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    def luminance(rgb: tuple[float, float, float]) -> float:
        linear = [
            (x / 255 / 12.92) if x / 255 <= 0.04045 else ((x / 255 + 0.055) / 1.055) ** 2.4
            for x in rgb
        ]
        return sum(x * w for x, w in zip(linear, (0.2126, 0.7152, 0.0722), strict=True))

    a_l, b_l = luminance(a), luminance(b)
    return (max(a_l, b_l) + 0.05) / (min(a_l, b_l) + 0.05)


def _validate_user_contrast(
    tokens: dict[str, str | int | float], mode: SkinMode, variant: SkinVariant
) -> None:
    # Existing CSS base values; only validate explicit custom combinations.
    defaults = (
        {
            "bg": "#fafafa",
            "surface": "#ffffff",
            "fg": "#181a20",
            "dim": "#5c6373",
            "primary": "#4f46e5",
            "on-primary": "#ffffff",
            "bubble-user-bg": "#eff2f7",
            "bubble-user-fg": "#181a20",
        }
        if mode == "light"
        else {
            "bg": "#0b0c10",
            "surface": "#12141a",
            "fg": "#e6e8ee",
            "dim": "#8d95a6",
            "primary": "#63a4ff",
            "on-primary": "#08101c",
            "bubble-user-bg": "#1b1e26",
            "bubble-user-fg": "#eceff5",
        }
    )
    if variant == "comic":
        defaults.update(
            bg="#08080a",
            surface="#111114",
            fg="#fafafa",
            dim="#a1a1aa",
            primary="#e60012",
            accent="#ffd60a",
        )

    def value(key: str) -> str:
        return str(tokens.get(key, defaults[key]))

    bg = _rgb(value("bg"), (0, 0, 0))
    surface = _rgb(value("surface"), bg)
    checks = [
        ("fg", "bg", bg, 4.5),
        ("fg", "surface", surface, 4.5),
        ("dim", "bg", bg, 3.0),
        ("dim", "surface", surface, 3.0),
        ("bubble-user-fg", "bubble-user-bg", _rgb(value("bubble-user-bg"), surface), 4.5),
    ]
    for key in ("sidebar", "card-inner", "boost", "raised", "inset", "bubble-assistant-bg"):
        if key in tokens:
            checks.append(("fg", key, _rgb(str(tokens[key]), surface), 4.5))
    # Comic's foreground is derived from its primary color below, not inherited blindly.
    if variant != "comic" or "on-primary" in tokens:
        checks.append(("on-primary", "primary", _rgb(value("primary"), bg), 4.5))
    for fg_key, bg_key, background, minimum in checks:
        if fg_key not in tokens and bg_key not in tokens:
            continue
        if _contrast(_rgb(value(fg_key), background), background) < minimum:
            raise PresetValidationError(
                f"tokens.{fg_key} 与 {bg_key} 对比度不足（至少 {minimum}:1）",
                field=f"tokens.{fg_key}",
            )

    if variant == "comic":
        if "accent" in tokens and _contrast(_rgb(value("accent"), bg), (9, 9, 11)) < 4.5:
            raise PresetValidationError("comic 强调色与深色文字对比度不足", field="tokens.accent")
        primary = _rgb(value("primary"), bg)
        if "on-primary" not in tokens:
            light = _contrast((255, 255, 255), primary)
            dark = _contrast((0, 0, 0), primary)
            tokens["on-primary"] = "#ffffff" if light >= dark else "#000000"


def _derive_swatches(mode: SkinMode, tokens: Mapping[str, Any]) -> tuple[str, ...]:
    derived: list[str] = []
    for key in ("bg", "primary", "accent", "purple"):
        val = tokens.get(key)
        if isinstance(val, str) and HEX_COLOR_RE.fullmatch(val) and val not in derived:
            derived.append(val)
    if derived:
        return tuple(derived[:6])
    return _DEFAULT_SWATCHES_BY_MODE[mode]


def _validate_common_manifest(
    data: Any,
    *,
    expected_kind: PresetKind,
    expected_id: str | None,
    allowed_keys: frozenset[str],
) -> tuple[str, str, str, int, str | None, str | None, str | None]:
    if not isinstance(data, Mapping):
        raise PresetValidationError("manifest 必须是 JSON 对象")
    unknown = sorted(str(k) for k in data if k not in allowed_keys)
    if unknown:
        raise PresetValidationError(
            f"manifest 包含未声明字段：{', '.join(unknown[:6])}",
            field=unknown[0],
        )
    schema_version = data.get("schemaVersion")
    if not _is_int(schema_version) or schema_version != PRESET_SCHEMA_VERSION:
        raise PresetValidationError(
            f"不支持的 schemaVersion：{schema_version!r}（仅支持 {PRESET_SCHEMA_VERSION}）",
            field="schemaVersion",
        )
    kind = data.get("kind")
    if kind != expected_kind:
        raise PresetValidationError(
            f"kind 必须为 {expected_kind!r}，实际为 {kind!r}",
            field="kind",
        )
    preset_id = validate_preset_id(data.get("id"), field="id")
    if expected_id is not None and preset_id != expected_id:
        raise PresetValidationError(
            f"manifest id ({preset_id}) 与目录名 ({expected_id}) 不一致",
            field="id",
        )
    name = _validate_text(data.get("name"), field="name", min_len=1, max_len=64)
    description = (
        _validate_optional_text(data.get("description"), field="description", max_len=256) or ""
    )
    version = _validate_optional_text(data.get("version"), field="version", max_len=64)
    author = _validate_optional_text(data.get("author"), field="author", max_len=64)
    license_text = _validate_optional_text(data.get("license"), field="license", max_len=64)
    raw_order = data.get("order", DEFAULT_PRESET_ORDER)
    if not _is_int(raw_order) or raw_order < 0 or raw_order > 1_000_000:
        raise PresetValidationError("order 必须是非负整数", field="order")
    return preset_id, name, description, int(raw_order), version, author, license_text


def validate_skin_manifest(
    data: Any,
    *,
    origin: PresetOrigin,
    expected_id: str | None = None,
) -> SkinPreset:
    """严格校验 v1 皮肤 manifest，返回只读 SkinPreset 投影。"""
    preset_id, name, description, order, version, author, license_text = _validate_common_manifest(
        data,
        expected_kind="skin",
        expected_id=expected_id,
        allowed_keys=SKIN_MANIFEST_KEYS,
    )
    if origin == "user" and preset_id in RESERVED_SKIN_IDS:
        raise PresetValidationError(f"用户皮肤不能占用内置或保留 ID：{preset_id}", field="id")

    raw_mode = data.get("mode")
    if not isinstance(raw_mode, str) or raw_mode not in SKIN_MODES:
        raise PresetValidationError("mode 必须是 dark 或 light", field="mode")
    mode: SkinMode = "light" if raw_mode == "light" else "dark"

    raw_variant = data.get("variant", "standard")
    if not isinstance(raw_variant, str) or raw_variant not in SKIN_VARIANTS:
        raise PresetValidationError("variant 必须是 standard 或 comic", field="variant")
    variant: SkinVariant = "comic" if raw_variant == "comic" else "standard"
    if variant == "comic" and mode != "dark":
        raise PresetValidationError("comic 变体目前仅支持深色模式", field="mode")

    tokens = _validate_tokens(data.get("tokens"))
    if origin == "user":
        _validate_user_contrast(tokens, mode, variant)

    raw_swatches = data.get("swatches")
    if raw_swatches is None:
        swatches = _derive_swatches(mode, tokens)
    else:
        if not isinstance(raw_swatches, list) or not (1 <= len(raw_swatches) <= 6):
            raise PresetValidationError("swatches 必须是 1–6 个颜色的数组", field="swatches")
        swatches = tuple(
            _validate_hex_color(item, field=f"swatches[{idx}]")
            for idx, item in enumerate(raw_swatches)
        )

    canonical = json.dumps(
        {
            "id": preset_id,
            "name": name,
            "description": description,
            "mode": mode,
            "variant": variant,
            "order": order,
            "swatches": list(swatches),
            "tokens": tokens,
            "version": version,
            "author": author,
            "license": license_text,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()[:16]

    return SkinPreset(
        id=preset_id,
        name=name,
        description=description,
        mode=mode,
        variant=variant,
        order=order,
        swatches=swatches,
        tokens=tokens,
        origin=origin,
        version=version,
        author=author,
        license=license_text,
        digest=digest,
    )


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(file_attrs & reparse_flag)


def _read_bounded_regular_file(
    path: Path, max_bytes: int, *, expected_parent: Path, trusted_builtin: bool = False
) -> bytes:
    """有界读取常规文件；仅发行包自带的可信资产允许包管理器使用硬链接。"""
    if _is_reparse_or_symlink(path):
        raise PresetValidationError(f"拒绝读取符号链接或重解析点：{path.name}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        if any(
            _is_reparse_or_symlink(p)
            for p in (expected_parent, expected_parent.parent, expected_parent.parent.parent)
        ):
            raise PresetValidationError("预设根或包目录不可用")
        parent_resolved = expected_parent.resolve(strict=True)
        if path.resolve(strict=True).parent != parent_resolved:
            raise PresetValidationError(f"文件越界：{path.name}")
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or (not trusted_builtin and before.st_nlink != 1):
            raise PresetValidationError(f"不是独立常规文件：{path.name}")
        fd = os.open(path, flags)
    except (OSError, RuntimeError) as exc:
        raise PresetValidationError(f"无法打开文件：{path.name}") from exc

    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or (not trusted_builtin and st.st_nlink != 1)
            or (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino)
        ):
            raise PresetValidationError(f"不是常规文件：{path.name}")
        if st.st_size > max_bytes:
            raise PresetValidationError(f"文件超过大小上限（{max_bytes} 字节）：{path.name}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise PresetValidationError(f"文件超过大小上限（{max_bytes} 字节）：{path.name}")
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as exc:
        raise PresetValidationError(f"无法读取文件：{path.name}") from exc
    finally:
        os.close(fd)


def _is_animated_png(data: bytes) -> bool:
    """检查 PNG 在首个 IDAT 之前是否出现 acTL（APNG 动画块）。"""
    if len(data) < 8 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    pos = 8
    length = len(data)
    while pos + 8 <= length:
        chunk_len = int.from_bytes(data[pos : pos + 4], "big")
        chunk_type = data[pos + 4 : pos + 8]
        if chunk_type == b"acTL":
            return True
        if chunk_type == b"IDAT":
            return False
        pos += 12 + chunk_len
    return False


def _is_animated_webp(data: bytes) -> bool:
    """检查 WebP 是否带有 VP8X 动画标记或 ANIM 块。"""
    if len(data) < 16 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return False
    pos = 12
    length = len(data)
    while pos + 8 <= length:
        fourcc = data[pos : pos + 4]
        chunk_len = int.from_bytes(data[pos + 4 : pos + 8], "little")
        if fourcc == b"ANIM":
            return True
        if fourcc == b"VP8X" and pos + 9 <= length:
            flags = data[pos + 8]
            if flags & 0x02:
                return True
        pos += 8 + chunk_len + (chunk_len % 2)
    return False


def _validate_avatar_filename(raw: Any, *, origin: PresetOrigin, field: str) -> str:
    if not isinstance(raw, str) or not AVATAR_FILE_RE.fullmatch(raw):
        raise PresetValidationError(
            f"{field} 必须是合法的小写 ASCII 单级文件名",
            field=field,
        )
    stem = Path(raw).stem.lower()
    if stem in WINDOWS_DEVICE_NAMES:
        raise PresetValidationError(f"{field} 不能使用系统保留文件名：{raw}", field=field)
    suffix = Path(raw).suffix.lower()
    if origin == "user" and suffix == ".svg":
        raise PresetValidationError("用户头像包仅支持静态 PNG/JPEG/WebP，不支持 SVG", field=field)
    return raw


def _validate_avatar_image_bytes(
    data: bytes,
    *,
    filename: str,
    origin: PresetOrigin,
) -> str:
    """校验头像图片真实格式与尺寸限制，返回可信 MIME 类型。"""
    if not data:
        raise PresetValidationError(f"图片为空：{filename}")
    suffix = Path(filename).suffix.lower()
    if suffix == ".svg":
        if origin != "builtin":
            raise PresetValidationError("用户头像包不支持 SVG")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PresetValidationError(f"内置 SVG 不是有效 UTF-8：{filename}") from exc
        if "<svg" not in text.lower():
            raise PresetValidationError(f"内置 SVG 格式无效：{filename}")
        return "image/svg+xml"

    expected_mime = _EXT_TO_USER_MIME.get(suffix)
    if expected_mime is None:
        raise PresetValidationError(f"不支持的图片扩展名：{filename}")
    sniffed = sniff_image_media_type(data)
    if sniffed != expected_mime:
        raise PresetValidationError(
            f"图片真实格式（{sniffed or 'unknown'}）与扩展名 {suffix} 不匹配：{filename}"
        )
    if sniffed == "image/png" and _is_animated_png(data):
        raise PresetValidationError(f"不支持动画 PNG（APNG）：{filename}")
    if sniffed == "image/webp" and _is_animated_webp(data):
        raise PresetValidationError(f"不支持动画 WebP：{filename}")

    size = probe_image_size(data)
    if size is None:
        raise PresetValidationError(f"无法解析图片尺寸：{filename}")
    width, height = size
    if (
        width < 1
        or height < 1
        or width > MAX_AVATAR_IMAGE_DIM
        or height > MAX_AVATAR_IMAGE_DIM
        or width * height > MAX_AVATAR_IMAGE_PIXELS
    ):
        raise PresetValidationError(f"图片尺寸超出限制（{width}×{height}）：{filename}")
    return expected_mime


def _decode_manifest(raw: bytes) -> Any:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result or _has_control_chars(key):
                raise PresetValidationError("manifest 包含重复或非法字段")
            result[key] = value
        return result

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise PresetValidationError("manifest.json 不是有效的 UTF-8 JSON") from exc


def _validate_avatar_group_dir(
    pack_dir: Path,
    *,
    origin: PresetOrigin,
    expected_id: str,
    read_budget: list[int] | None = None,
) -> AvatarGroupPreset:
    manifest_path = pack_dir / "manifest.json"
    raw_bytes = _read_bounded_regular_file(
        manifest_path,
        MAX_MANIFEST_BYTES,
        expected_parent=pack_dir,
        trusted_builtin=origin == "builtin",
    )
    data = _decode_manifest(raw_bytes)

    preset_id, name, description, order, version, author, license_text = _validate_common_manifest(
        data,
        expected_kind="avatars",
        expected_id=expected_id,
        allowed_keys=AVATAR_MANIFEST_KEYS,
    )

    raw_items = data.get("items")
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= MAX_AVATAR_ITEMS_PER_GROUP):
        raise PresetValidationError(
            f"items 必须是 1–{MAX_AVATAR_ITEMS_PER_GROUP} 项的数组",
            field="items",
        )

    seen_ids: set[str] = set()
    seen_files: set[str] = set()
    items: list[AvatarPresetItem] = []
    total_bytes = 0

    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, Mapping):
            raise PresetValidationError(f"items[{idx}] 必须是对象", field=f"items[{idx}]")
        unknown_item_keys = sorted(str(k) for k in entry if k not in AVATAR_ITEM_KEYS)
        if unknown_item_keys:
            raise PresetValidationError(
                f"items[{idx}] 包含未声明字段：{', '.join(unknown_item_keys)}",
                field=f"items[{idx}]",
            )
        item_id = validate_preset_id(entry.get("id"), field=f"items[{idx}].id")
        if item_id == "export":
            raise PresetValidationError("头像条目 ID export 为保留路由", field=f"items[{idx}].id")
        if item_id in seen_ids:
            raise PresetValidationError(f"组内存在重复头像 ID：{item_id}", field=f"items[{idx}].id")
        seen_ids.add(item_id)

        label = _validate_text(
            entry.get("label"),
            field=f"items[{idx}].label",
            min_len=1,
            max_len=64,
        )
        filename = _validate_avatar_filename(
            entry.get("file"),
            origin=origin,
            field=f"items[{idx}].file",
        )
        file_key = filename.lower()
        if file_key in seen_files:
            raise PresetValidationError(
                f"组内存在重复或大小写冲突的文件名：{filename}",
                field=f"items[{idx}].file",
            )
        seen_files.add(file_key)

        img_path = pack_dir / filename
        limit = min(MAX_AVATAR_IMAGE_BYTES, MAX_PACK_IMAGE_BYTES - total_bytes)
        if read_budget is not None:
            limit = min(limit, read_budget[0])
        if limit <= 0:
            raise PresetValidationError("头像目录超过总读取预算")
        img_bytes = _read_bounded_regular_file(
            img_path,
            limit,
            expected_parent=pack_dir,
            trusted_builtin=origin == "builtin",
        )
        if read_budget is not None:
            read_budget[0] -= len(img_bytes)
        total_bytes += len(img_bytes)
        if total_bytes > MAX_PACK_IMAGE_BYTES:
            raise PresetValidationError("头像包超过总图片大小上限")
        media_type = _validate_avatar_image_bytes(
            img_bytes,
            filename=filename,
            origin=origin,
        )
        img_digest = hashlib.sha256(img_bytes).hexdigest()[:16]
        items.append(
            AvatarPresetItem(
                id=item_id,
                label=label,
                file=filename,
                media_type=media_type,
                digest=img_digest,
            )
        )

    canonical = json.dumps(
        {
            "id": preset_id,
            "name": name,
            "description": description,
            "order": order,
            "version": version,
            "author": author,
            "license": license_text,
            "items": [
                {"id": item.id, "label": item.label, "file": item.file, "digest": item.digest}
                for item in items
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()[:16]

    return AvatarGroupPreset(
        id=preset_id,
        name=name,
        description=description,
        order=order,
        items=tuple(items),
        origin=origin,
        version=version,
        author=author,
        license=license_text,
        digest=digest,
    )


def _iter_direct_subdirs(
    kind_root: Path, *, kind: PresetKind, origin: PresetOrigin, warnings: list[PresetWarning]
) -> list[Path]:
    if (
        _is_reparse_or_symlink(kind_root.parent)
        or _is_reparse_or_symlink(kind_root)
        or not kind_root.is_dir()
    ):
        return []
    try:
        entries = list(islice(kind_root.iterdir(), MAX_DIRECTORY_ENTRIES + 1))
        if len(entries) > MAX_DIRECTORY_ENTRIES:
            warnings.append(PresetWarning(kind, origin, "", "目录条目超过扫描上限"))
            return []
        entries.sort(key=lambda p: (p.name.lower(), p.name))
    except OSError:
        return []
    return [entry for entry in entries if not entry.name.startswith(".")]


def _scan_skins_dir(
    kind_root: Path,
    *,
    origin: PresetOrigin,
    reserved_ids: set[str],
    warnings: list[PresetWarning],
) -> list[SkinPreset]:
    loaded: list[SkinPreset] = []
    seen_casefold: set[str] = set()
    for entry in _iter_direct_subdirs(kind_root, kind="skin", origin=origin, warnings=warnings):
        if len(loaded) >= MAX_PACKS_PER_KIND:
            warnings.append(
                PresetWarning(
                    kind="skin",
                    origin=origin,
                    id=entry.name[:48],
                    message=f"超过单类预设包数量上限（{MAX_PACKS_PER_KIND}）",
                )
            )
            break
        dir_name = entry.name
        if _is_reparse_or_symlink(entry) or not entry.is_dir():
            warnings.append(
                PresetWarning(
                    kind="skin",
                    origin=origin,
                    id=dir_name[:48],
                    message="忽略非常规目录或符号链接",
                )
            )
            continue
        try:
            pack_id = validate_preset_id(dir_name, field="id")
            if pack_id.lower() in seen_casefold:
                raise PresetValidationError(f"目录名存在大小写冲突：{dir_name}")
            if origin == "user" and (pack_id in reserved_ids or pack_id in RESERVED_SKIN_IDS):
                raise PresetValidationError(f"用户皮肤不能覆盖内置或保留 ID：{pack_id}")
            raw_bytes = _read_bounded_regular_file(
                entry / "manifest.json",
                MAX_MANIFEST_BYTES,
                expected_parent=entry,
                trusted_builtin=origin == "builtin",
            )
            data = _decode_manifest(raw_bytes)
            skin = validate_skin_manifest(data, origin=origin, expected_id=pack_id)
        except PresetValidationError as exc:
            warnings.append(
                PresetWarning(
                    kind="skin",
                    origin=origin,
                    id=dir_name[:48],
                    message=str(exc),
                )
            )
            continue
        seen_casefold.add(pack_id.lower())
        loaded.append(skin)
    return loaded


def _scan_avatars_dir(
    kind_root: Path,
    *,
    origin: PresetOrigin,
    reserved_ids: set[str],
    warnings: list[PresetWarning],
) -> list[AvatarGroupPreset]:
    loaded: list[AvatarGroupPreset] = []
    read_budget = [MAX_CATALOG_IMAGE_BYTES]
    seen_casefold: set[str] = set()
    for entry in _iter_direct_subdirs(kind_root, kind="avatars", origin=origin, warnings=warnings):
        if len(loaded) >= MAX_PACKS_PER_KIND:
            warnings.append(
                PresetWarning(
                    kind="avatars",
                    origin=origin,
                    id=entry.name[:48],
                    message=f"超过单类预设包数量上限（{MAX_PACKS_PER_KIND}）",
                )
            )
            break
        dir_name = entry.name
        if _is_reparse_or_symlink(entry) or not entry.is_dir():
            warnings.append(
                PresetWarning(
                    kind="avatars",
                    origin=origin,
                    id=dir_name[:48],
                    message="忽略非常规目录或符号链接",
                )
            )
            continue
        try:
            pack_id = validate_preset_id(dir_name, field="id")
            if pack_id.lower() in seen_casefold:
                raise PresetValidationError(f"目录名存在大小写冲突：{dir_name}")
            if origin == "user" and pack_id in (reserved_ids | BUILTIN_AVATAR_IDS):
                raise PresetValidationError(f"用户头像组不能覆盖内置 ID：{pack_id}")
            if read_budget[0] <= 0:
                warnings.append(PresetWarning("avatars", origin, pack_id, "头像目录超过总读取预算"))
                break
            group = _validate_avatar_group_dir(
                entry, origin=origin, expected_id=pack_id, read_budget=read_budget
            )
        except PresetValidationError as exc:
            warnings.append(
                PresetWarning(
                    kind="avatars",
                    origin=origin,
                    id=dir_name[:48],
                    message=str(exc),
                )
            )
            continue
        seen_casefold.add(pack_id.lower())
        loaded.append(group)
    return loaded


def _compute_catalog_revision(
    skins: list[SkinPreset],
    avatar_groups: list[AvatarGroupPreset],
) -> str:
    hasher = hashlib.sha256()
    for skin in skins:
        hasher.update(f"skin:{skin.origin}:{skin.id}:{skin.digest}\n".encode())
    for group in avatar_groups:
        hasher.update(f"avatars:{group.origin}:{group.id}:{group.digest}\n".encode())
    return hasher.hexdigest()[:16]


def load_preset_catalog(
    *,
    builtin_root: Path | None = None,
    user_root: Path | None = None,
) -> PresetCatalog:
    """扫描内置与用户预设目录，返回确定性排序与确定性 revision 的只读目录快照。"""
    b_root = builtin_root if builtin_root is not None else default_builtin_presets_root()
    u_root = user_root if user_root is not None else default_user_presets_root()
    warnings: list[PresetWarning] = []

    builtin_skins = _scan_skins_dir(
        b_root / "skins",
        origin="builtin",
        reserved_ids=set(),
        warnings=warnings,
    )
    builtin_skin_ids = {skin.id for skin in builtin_skins}
    user_skins = _scan_skins_dir(
        u_root / "skins",
        origin="user",
        reserved_ids=builtin_skin_ids,
        warnings=warnings,
    )
    skins = sorted([*builtin_skins, *user_skins], key=lambda s: (s.order, s.id))

    builtin_groups = _scan_avatars_dir(
        b_root / "avatars",
        origin="builtin",
        reserved_ids=set(),
        warnings=warnings,
    )
    builtin_group_ids = {group.id for group in builtin_groups}
    user_groups = _scan_avatars_dir(
        u_root / "avatars",
        origin="user",
        reserved_ids=builtin_group_ids,
        warnings=warnings,
    )
    avatar_groups = sorted([*builtin_groups, *user_groups], key=lambda g: (g.order, g.id))

    revision = _compute_catalog_revision(skins, avatar_groups)
    return PresetCatalog(
        revision=revision,
        skins=tuple(skins),
        avatar_groups=tuple(avatar_groups),
        warnings=tuple(warnings[:MAX_WARNINGS]),
    )


def read_preset_avatar_asset(
    group_id: str,
    item_id: str,
    *,
    builtin_root: Path | None = None,
    user_root: Path | None = None,
) -> tuple[bytes, str, PresetOrigin, str] | None:
    """按已校验的 (group_id, item_id) 受控读取单个预设头像资产。

    返回 ``(data, media_type, origin, digest)``；不存在或校验不通过时返回 ``None``。
    """
    try:
        clean_group = validate_preset_id(group_id, field="group_id")
        clean_item = validate_preset_id(item_id, field="item_id")
    except PresetValidationError:
        return None

    b_root = builtin_root if builtin_root is not None else default_builtin_presets_root()
    u_root = user_root if user_root is not None else default_user_presets_root()
    builtin_dir = b_root / "avatars" / clean_group
    if clean_group in BUILTIN_AVATAR_IDS or builtin_dir.exists():
        origin: PresetOrigin = "builtin"
        pack_dir = builtin_dir
    else:
        origin = "user"
        pack_dir = u_root / "avatars" / clean_group
    if _is_reparse_or_symlink(pack_dir) or not pack_dir.is_dir():
        return None
    try:
        group = _validate_avatar_group_dir(pack_dir, origin=origin, expected_id=clean_group)
        item = next((it for it in group.items if it.id == clean_item), None)
        if item is None:
            return None
        data = _read_bounded_regular_file(
            pack_dir / item.file,
            MAX_AVATAR_IMAGE_BYTES,
            expected_parent=pack_dir,
            trusted_builtin=origin == "builtin",
        )
        media_type = _validate_avatar_image_bytes(data, filename=item.file, origin=origin)
        digest = hashlib.sha256(data).hexdigest()[:16]
        if digest != item.digest:
            return None
    except PresetValidationError:
        return None
    return data, media_type, group.origin, digest


def _kind_dirname(kind: str) -> tuple[PresetKind, str]:
    if kind == "skin":
        return "skin", "skins"
    if kind == "avatars":
        return "avatars", "avatars"
    raise PresetValidationError(f"不支持的预设类型：{kind!r}", field="kind")


def _presets_lock_path(user_root: Path) -> Path:
    return user_root / ".presets.lock"


def _ensure_safe_directory(path: Path) -> None:
    """Refuse redirected writable folders; parent home is operator-owned."""
    try:
        if not os.path.lexists(path):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if _is_reparse_or_symlink(path) or not path.is_dir():
            raise PresetForbiddenError("预设存储目录不是独立常规目录")
    except OSError as exc:
        raise PresetError("预设存储目录不可用", status_code=503) from exc


@contextlib.contextmanager
def _locked_presets(user_root: Path, *, exclusive: bool) -> Iterator[None]:
    _ensure_safe_directory(user_root)
    lock = _presets_lock_path(user_root)
    if os.path.lexists(lock):
        try:
            st = lock.lstat()
            if _is_reparse_or_symlink(lock) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise PresetForbiddenError("预设锁不是独立常规文件")
        except OSError as exc:
            raise PresetError("预设锁不可用", status_code=503) from exc
    deadline = time.monotonic() + PRESET_LOCK_TIMEOUT_SECONDS
    while True:
        with hold_io_lock(lock, exclusive=exclusive, blocking=False) as locked:
            if locked:
                yield
                return
        if time.monotonic() >= deadline:
            raise PresetError("无法获取预设目录锁，请稍后重试", status_code=503, code="lock_busy")
        time.sleep(0.05)


def _bounded_children(path: Path) -> list[Path]:
    entries = list(islice(path.iterdir(), MAX_DIRECTORY_ENTRIES + 1))
    if len(entries) > MAX_DIRECTORY_ENTRIES:
        raise PresetPayloadTooLargeError("预设目录条目超过上限")
    return entries


def _dir_size_bytes(root: Path) -> int:
    # Quota includes all direct pack files plus crash leftovers, not just valid catalog rows.
    total = 0
    for kind_dir in ("skins", "avatars", ".staging", ".trash"):
        base = root / kind_dir
        if not os.path.lexists(base):
            continue
        _ensure_safe_directory(base)
        for pack in _bounded_children(base):
            if _is_reparse_or_symlink(pack) or not pack.is_dir():
                raise PresetForbiddenError("预设存储含非常规包目录")
            for child in _bounded_children(pack):
                st = child.lstat()
                if (
                    _is_reparse_or_symlink(child)
                    or not stat.S_ISREG(st.st_mode)
                    or st.st_nlink != 1
                ):
                    raise PresetForbiddenError("预设存储含非常规文件")
                total += st.st_size
                if total > MAX_USER_PRESETS_TOTAL_BYTES:
                    return total
    return total


@contextlib.contextmanager
def _staged_pack(user_root: Path, *, kind: PresetKind, size: int) -> Iterator[Path]:
    # Serialize staging too: no concurrent imports can consume unreserved disk space.
    with _locked_presets(user_root, exclusive=True):
        if _dir_size_bytes(user_root) + size > MAX_USER_PRESETS_TOTAL_BYTES:
            raise PresetPayloadTooLargeError("用户预设存储空间已超出配额上限（256 MiB）")
        staging_root = user_root / ".staging"
        _ensure_safe_directory(staging_root)
        stage_dir = staging_root / f"{kind}-{secrets.token_hex(8)}"
        stage_dir.mkdir(exist_ok=False, mode=0o700)
        try:
            yield stage_dir
        finally:
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)


def _manifest_tokens(skin: SkinPreset) -> dict[str, Any]:
    # Catalog values are CSS-ready; portable manifests must use the structured RGBA contract.
    tokens: dict[str, Any] = {}
    for key, value in skin.tokens.items():
        if isinstance(value, str) and value.startswith("rgba("):
            r, g, b, alpha = value[5:-1].split(",")
            tokens[key] = {"rgb": [int(r), int(g), int(b)], "alpha": float(alpha)}
        else:
            tokens[key] = value
    return tokens


def _canonical_skin_manifest_dict(skin: SkinPreset) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schemaVersion": PRESET_SCHEMA_VERSION,
        "kind": "skin",
        "id": skin.id,
        "name": skin.name,
        "mode": skin.mode,
        "variant": skin.variant,
        "order": skin.order,
        "swatches": list(skin.swatches),
    }
    if skin.description:
        payload["description"] = skin.description
    if skin.tokens:
        payload["tokens"] = _manifest_tokens(skin)
    if skin.version is not None:
        payload["version"] = skin.version
    if skin.author is not None:
        payload["author"] = skin.author
    if skin.license is not None:
        payload["license"] = skin.license
    return payload


def _canonical_avatar_manifest_dict(group: AvatarGroupPreset) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schemaVersion": PRESET_SCHEMA_VERSION,
        "kind": "avatars",
        "id": group.id,
        "name": group.name,
        "order": group.order,
        "items": [{"id": item.id, "label": item.label, "file": item.file} for item in group.items],
    }
    if group.description:
        payload["description"] = group.description
    if group.version is not None:
        payload["version"] = group.version
    if group.author is not None:
        payload["author"] = group.author
    if group.license is not None:
        payload["license"] = group.license
    return payload


def _publish_staged_pack(
    stage_dir: Path,
    *,
    kind: PresetKind,
    preset_id: str,
    staged_bytes: int,
    builtin_root: Path,
    user_root: Path,
) -> PresetMutationResult:
    """在跨进程排他锁内复核冲突与配额，并原子发布到正式用户目录。"""
    _, kind_dir = _kind_dirname(kind)
    builtin_target = builtin_root / kind_dir / preset_id
    reserved = RESERVED_SKIN_IDS if kind == "skin" else BUILTIN_AVATAR_IDS
    if os.path.lexists(builtin_target) or preset_id in reserved:
        raise PresetForbiddenError(f"不能占用内置或保留预设 ID：{preset_id}", field="id")

    dest_parent = user_root / kind_dir
    _ensure_safe_directory(dest_parent)
    existing_dirs = _bounded_children(dest_parent)
    if len(existing_dirs) >= MAX_PACKS_PER_KIND:
        raise PresetPayloadTooLargeError(f"用户 {kind} 预设包数量已达上限")
    if any(entry.name.casefold() == preset_id.casefold() for entry in existing_dirs):
        raise PresetConflictError(f"预设 ID 已存在：{preset_id}", field="id")
    # The stage is already counted by _dir_size_bytes under the same lock.
    if (
        staged_bytes > MAX_IMPORT_UNPACKED_BYTES
        or _dir_size_bytes(user_root) > MAX_USER_PRESETS_TOTAL_BYTES
    ):
        raise PresetPayloadTooLargeError("用户预设存储空间或包大小已超出上限")

    dest = dest_parent / preset_id
    if os.path.lexists(dest):
        raise PresetConflictError(f"预设 ID 已存在：{preset_id}", field="id")
    try:
        os.rename(stage_dir, dest)
    except OSError as exc:
        raise PresetConflictError(f"无法发布预设包：{preset_id}") from exc
    catalog = load_preset_catalog(builtin_root=builtin_root, user_root=user_root)
    return PresetMutationResult(kind=kind, id=preset_id, revision=catalog.revision)


def import_preset_json(
    raw_bytes: bytes,
    *,
    builtin_root: Path | None = None,
    user_root: Path | None = None,
) -> PresetMutationResult:
    """导入单个纯 JSON 皮肤预设（事务化暂存 + 跨进程锁原子发布）。"""
    if len(raw_bytes) > MAX_MANIFEST_BYTES:
        raise PresetPayloadTooLargeError(f"皮肤 JSON 超过上限（{MAX_MANIFEST_BYTES} 字节）")
    parsed = _decode_manifest(raw_bytes)

    skin = validate_skin_manifest(parsed, origin="user")
    b_root = builtin_root if builtin_root is not None else default_builtin_presets_root()
    u_root = user_root if user_root is not None else default_user_presets_root()

    manifest_bytes = (
        json.dumps(_canonical_skin_manifest_dict(skin), ensure_ascii=False, indent=2) + "\n"
    ).encode()
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise PresetPayloadTooLargeError("规范 manifest 超过上限")
    with _staged_pack(u_root, kind="skin", size=len(manifest_bytes)) as stage_dir:
        (stage_dir / "manifest.json").write_bytes(manifest_bytes)
        return _publish_staged_pack(
            stage_dir,
            kind="skin",
            preset_id=skin.id,
            staged_bytes=len(manifest_bytes),
            builtin_root=b_root,
            user_root=u_root,
        )


def _validate_zip_entry_name(name: str) -> str:
    if name == "manifest.json":
        return name
    return _validate_avatar_filename(name, origin="user", field="zip.entry")


def _check_zip_directory_bounds(raw_zip: bytes) -> None:
    # Limit central directory before ZipFile allocates a ZipInfo per entry. v1 packs
    # have no need for ZIP64, split archives, self-extracting headers or huge metadata.
    offset = raw_zip.rfind(b"PK\x05\x06", max(0, len(raw_zip) - 65557))
    if offset < 0 or len(raw_zip) - offset < 22:
        raise PresetValidationError("ZIP 缺少结束目录")
    _, disk, directory_disk, disk_count, count, size, start, comment = struct.unpack_from(
        "<4s4H2LH", raw_zip, offset
    )
    if disk or directory_disk or disk_count != count or offset + 22 + comment != len(raw_zip):
        raise PresetValidationError("ZIP 目录格式不受支持")
    if count > MAX_AVATAR_ITEMS_PER_GROUP + 1 or size > MAX_ZIP_DIRECTORY_BYTES:
        raise PresetPayloadTooLargeError("ZIP 目录条目或元数据超过上限")
    if start + size != offset:
        raise PresetValidationError("ZIP 目录偏移不合法")


def _read_zip_entries_bounded(raw_zip: bytes) -> dict[str, bytes]:
    """安全流式读取 ZIP 根层常规文件，严格防御路径穿越、符号链接与 ZIP 炸弹。"""
    if len(raw_zip) > MAX_IMPORT_ZIP_BYTES:
        raise PresetPayloadTooLargeError(f"ZIP 压缩包超过上限（{MAX_IMPORT_ZIP_BYTES} 字节）")
    _check_zip_directory_bounds(raw_zip)
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_zip), "r")
    except (zipfile.BadZipFile, OSError, UnicodeError, ValueError) as exc:
        raise PresetValidationError("不是有效的 ZIP 压缩包") from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise PresetValidationError("ZIP 压缩包为空")
        if len(infos) > MAX_AVATAR_ITEMS_PER_GROUP + 1:
            raise PresetValidationError(
                f"ZIP 文件数量超过上限（最多 {MAX_AVATAR_ITEMS_PER_GROUP + 1} 个文件）"
            )

        entries: dict[str, bytes] = {}
        seen_casefold: set[str] = set()
        total_unpacked = 0

        for info in infos:
            if info.is_dir() or info.external_attr & 0x410:
                raise PresetValidationError(f"ZIP 不允许包含子目录：{info.filename!r}")
            if info.flag_bits & 0x1:
                raise PresetValidationError("不支持加密 ZIP 压缩包")
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode and not stat.S_ISREG(unix_mode):
                raise PresetValidationError(f"ZIP 包含非常规文件或符号链接：{info.filename!r}")

            if info.orig_filename != info.filename:
                raise PresetValidationError("ZIP 条目名称被截断")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise PresetValidationError("仅支持 ZIP store/deflate 压缩")
            name = _validate_zip_entry_name(info.filename)
            lower = name.lower()
            if lower in seen_casefold:
                raise PresetValidationError(f"ZIP 包含重复或大小写冲突的条目：{name}")
            seen_casefold.add(lower)

            file_limit = MAX_MANIFEST_BYTES if name == "manifest.json" else MAX_AVATAR_IMAGE_BYTES
            if (
                info.file_size > file_limit
                or total_unpacked + info.file_size > MAX_IMPORT_UNPACKED_BYTES
            ):
                raise PresetPayloadTooLargeError("ZIP 文件声明大小超出上限")
            chunks: list[bytes] = []
            entry_size = 0
            try:
                with zf.open(info, "r") as stream:
                    while True:
                        chunk = stream.read(65536)
                        if not chunk:
                            break
                        entry_size += len(chunk)
                        total_unpacked += len(chunk)
                        if entry_size > file_limit:
                            raise PresetPayloadTooLargeError(f"ZIP 内文件超过大小上限：{name}")
                        if total_unpacked > MAX_IMPORT_UNPACKED_BYTES:
                            raise PresetPayloadTooLargeError("ZIP 解压总大小超过上限（24 MiB）")
                        if (
                            info.compress_size > 0
                            and entry_size >= 4096
                            and (entry_size / info.compress_size) > MAX_ZIP_COMPRESSION_RATIO
                        ):
                            raise PresetPayloadTooLargeError(f"ZIP 压缩比异常，已拒绝：{name}")
                        chunks.append(chunk)
            except (
                zipfile.BadZipFile,
                RuntimeError,
                zlib.error,
                EOFError,
                OSError,
                NotImplementedError,
            ) as exc:
                raise PresetValidationError(f"ZIP 条目解压失败：{name}") from exc

            entries[name] = b"".join(chunks)

    if "manifest.json" not in entries:
        raise PresetValidationError("ZIP 根层缺少 manifest.json")
    return entries


def import_preset_zip(
    raw_zip: bytes,
    *,
    builtin_root: Path | None = None,
    user_root: Path | None = None,
) -> PresetMutationResult:
    """导入 ZIP 预设包（支持 skin 与 avatars），零 extractall、全量校验后原子发布。"""
    entries = _read_zip_entries_bounded(raw_zip)
    parsed = _decode_manifest(entries["manifest.json"])

    if not isinstance(parsed, Mapping):
        raise PresetValidationError("manifest.json 必须是 JSON 对象")
    kind, _ = _kind_dirname(str(parsed.get("kind", "")))

    b_root = builtin_root if builtin_root is not None else default_builtin_presets_root()
    u_root = user_root if user_root is not None else default_user_presets_root()
    with _staged_pack(u_root, kind=kind, size=sum(map(len, entries.values()))) as stage_dir:
        if kind == "skin":
            extra = sorted(name for name in entries if name != "manifest.json")
            if extra:
                raise PresetValidationError(
                    f"皮肤 ZIP 只能包含 manifest.json，发现多余文件：{', '.join(extra[:4])}"
                )
            skin = validate_skin_manifest(parsed, origin="user")
            manifest_bytes = (
                json.dumps(_canonical_skin_manifest_dict(skin), ensure_ascii=False, indent=2) + "\n"
            ).encode()
            if len(manifest_bytes) > MAX_MANIFEST_BYTES:
                raise PresetPayloadTooLargeError("规范 manifest 超过上限")
            (stage_dir / "manifest.json").write_bytes(manifest_bytes)
            return _publish_staged_pack(
                stage_dir,
                kind="skin",
                preset_id=skin.id,
                staged_bytes=len(manifest_bytes),
                builtin_root=b_root,
                user_root=u_root,
            )

        # kind == "avatars": 写出全部条目并用 _validate_avatar_group_dir 做完全一致的校验
        raw_items = parsed.get("items")
        if not isinstance(raw_items, list) or not (
            1 <= len(raw_items) <= MAX_AVATAR_ITEMS_PER_GROUP
        ):
            raise PresetValidationError(
                f"items 必须是 1–{MAX_AVATAR_ITEMS_PER_GROUP} 项的数组",
                field="items",
            )
        declared_files = {
            item.get("file")
            for item in raw_items
            if isinstance(item, Mapping) and isinstance(item.get("file"), str)
        }
        actual_files = {name for name in entries if name != "manifest.json"}
        undeclared = sorted(actual_files - declared_files)
        if undeclared:
            raise PresetValidationError(
                f"ZIP 包含 manifest 未声明的多余文件：{', '.join(undeclared[:4])}"
            )

        preset_id = validate_preset_id(parsed.get("id"), field="id")
        for name, content in entries.items():
            (stage_dir / name).write_bytes(content)

        group = _validate_avatar_group_dir(stage_dir, origin="user", expected_id=preset_id)
        canonical_bytes = (
            json.dumps(_canonical_avatar_manifest_dict(group), ensure_ascii=False, indent=2) + "\n"
        ).encode()
        if len(canonical_bytes) > MAX_MANIFEST_BYTES:
            raise PresetPayloadTooLargeError("规范 manifest 超过上限")
        (stage_dir / "manifest.json").write_bytes(canonical_bytes)
        total_staged = len(canonical_bytes) + sum(len(entries[item.file]) for item in group.items)
        return _publish_staged_pack(
            stage_dir,
            kind="avatars",
            preset_id=group.id,
            staged_bytes=total_staged,
            builtin_root=b_root,
            user_root=u_root,
        )


def export_preset(
    kind: str,
    preset_id: str,
    *,
    builtin_root: Path | None = None,
    user_root: Path | None = None,
) -> tuple[bytes, str, str]:
    """导出单个已校验的预设包（skin 为规范 JSON，avatars 为规范 ZIP）。

    返回 ``(payload_bytes, media_type, safe_download_filename)``。
    """
    clean_kind, _ = _kind_dirname(kind)
    clean_id = validate_preset_id(preset_id, field="id")
    b_root = builtin_root if builtin_root is not None else default_builtin_presets_root()
    u_root = user_root if user_root is not None else default_user_presets_root()

    with _locked_presets(u_root, exclusive=False):
        catalog = load_preset_catalog(builtin_root=b_root, user_root=u_root)
        if clean_kind == "skin":
            skin = next((s for s in catalog.skins if s.id == clean_id), None)
            if skin is None:
                raise PresetNotFoundError(f"找不到皮肤预设：{clean_id}")
            data = (
                json.dumps(_canonical_skin_manifest_dict(skin), ensure_ascii=False, indent=2) + "\n"
            ).encode()
            if len(data) > MAX_MANIFEST_BYTES:
                raise PresetPayloadTooLargeError("导出 manifest 超过大小上限")
            return data, "application/json; charset=utf-8", f"{clean_id}.skin.json"

        group = next((g for g in catalog.avatar_groups if g.id == clean_id), None)
        if group is None:
            raise PresetNotFoundError(f"找不到头像组预设：{clean_id}")

        base_root = b_root if group.origin == "builtin" else u_root
        pack_dir = base_root / "avatars" / group.id
        if _is_reparse_or_symlink(pack_dir) or not pack_dir.is_dir():
            raise PresetNotFoundError(f"找不到头像组目录：{clean_id}")

        manifest = _canonical_avatar_manifest_dict(group)
        # Built-in vector assets remain trusted display resources. Export only bundled raster
        # equivalents so a portable pack always conforms to the user import format.
        for entry in manifest["items"]:
            if entry["file"].endswith(".svg"):
                entry["file"] = entry["file"][:-4] + ".png"
        if len({entry["file"].casefold() for entry in manifest["items"]}) != len(group.items):
            raise PresetValidationError("导出资源文件名冲突")
        buf = io.BytesIO()
        fixed_date = (2026, 1, 1, 0, 0, 0)
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            manifest_info = zipfile.ZipInfo("manifest.json", date_time=fixed_date)
            manifest_info.compress_type = zipfile.ZIP_STORED
            manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
            if len(manifest_bytes) > MAX_MANIFEST_BYTES:
                raise PresetPayloadTooLargeError("导出 manifest 超过大小上限")
            total_unpacked = len(manifest_bytes)
            zf.writestr(manifest_info, manifest_bytes)
            for item in group.items:
                img_bytes = _read_bounded_regular_file(
                    pack_dir / item.file,
                    MAX_AVATAR_IMAGE_BYTES,
                    expected_parent=pack_dir,
                    trusted_builtin=group.origin == "builtin",
                )
                _validate_avatar_image_bytes(img_bytes, filename=item.file, origin=group.origin)
                if hashlib.sha256(img_bytes).hexdigest()[:16] != item.digest:
                    raise PresetConflictError("头像资源已变化，请刷新后重试")
                export_name = item.file
                if item.media_type == "image/svg+xml":
                    export_name = item.file[:-4] + ".png"
                    img_bytes = _read_bounded_regular_file(
                        pack_dir / export_name, MAX_AVATAR_IMAGE_BYTES, expected_parent=pack_dir,
                        trusted_builtin=group.origin == "builtin",
                    )
                    _validate_avatar_image_bytes(img_bytes, filename=export_name, origin="user")
                total_unpacked += len(img_bytes)
                if total_unpacked > MAX_IMPORT_UNPACKED_BYTES:
                    raise PresetPayloadTooLargeError("导出包超过可重新导入的展开大小上限")
                item_info = zipfile.ZipInfo(export_name, date_time=fixed_date)
                compressor = zlib.compressobj(wbits=-15)
                compressed = compressor.compress(img_bytes) + compressor.flush()
                item_info.compress_type = (
                    zipfile.ZIP_STORED
                    if len(img_bytes) >= 4096
                    and len(img_bytes) > len(compressed) * (MAX_ZIP_COMPRESSION_RATIO - 1)
                    else zipfile.ZIP_DEFLATED
                )
                zf.writestr(item_info, img_bytes)
        result = buf.getvalue()
        if len(result) > MAX_IMPORT_ZIP_BYTES:
            raise PresetPayloadTooLargeError("导出包超过可重新导入的 ZIP 大小上限")
        return result, "application/zip", f"{clean_id}.xsgent-preset.zip"


def delete_preset(
    kind: str,
    preset_id: str,
    *,
    builtin_root: Path | None = None,
    user_root: Path | None = None,
) -> PresetMutationResult:
    """删除单个用户预设包（仅限 user origin，跨进程排他锁 + 原子移入 .trash 后清理）。"""
    clean_kind, kind_dir = _kind_dirname(kind)
    clean_id = validate_preset_id(preset_id, field="id")
    b_root = builtin_root if builtin_root is not None else default_builtin_presets_root()
    u_root = user_root if user_root is not None else default_user_presets_root()

    with _locked_presets(u_root, exclusive=True):
        reserved = RESERVED_SKIN_IDS if clean_kind == "skin" else BUILTIN_AVATAR_IDS
        if os.path.lexists(b_root / kind_dir / clean_id) or clean_id in reserved:
            raise PresetForbiddenError(f"内置或保留预设不可删除：{clean_id}", field="id")

        kind_root = u_root / kind_dir
        if os.path.lexists(kind_root):
            _ensure_safe_directory(kind_root)
        target = kind_root / clean_id
        if not os.path.lexists(target) or _is_reparse_or_symlink(target) or not target.is_dir():
            raise PresetNotFoundError(f"找不到用户预设：{clean_id}")
        if target.resolve(strict=True).parent != kind_root.resolve(strict=True):
            raise PresetNotFoundError(f"找不到用户预设：{clean_id}")

        trash_root = u_root / ".trash"
        _ensure_safe_directory(trash_root)
        trashed = trash_root / f"del-{clean_kind}-{clean_id}-{secrets.token_hex(6)}"
        try:
            os.rename(target, trashed)
        except OSError as exc:
            raise PresetError(
                f"删除预设失败：{clean_id}",
                status_code=500,
                code="delete_failed",
            ) from exc

        shutil.rmtree(trashed, ignore_errors=True)
        catalog = load_preset_catalog(builtin_root=b_root, user_root=u_root)
        return PresetMutationResult(kind=clean_kind, id=clean_id, revision=catalog.revision)
