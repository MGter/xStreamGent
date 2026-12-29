"""Web 外观预设包（皮肤与头像组）Schema 校验、目录发现与受控资产读取（0041 41-B）。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, Literal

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


class PresetValidationError(ValueError):
    """预设包 manifest 或资产不符合 v1 契约。"""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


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

    tokens = _validate_tokens(data.get("tokens"))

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


def _read_bounded_regular_file(path: Path, max_bytes: int, *, expected_parent: Path) -> bytes:
    """以不跟随符号链接的方式有界读取常规文件，防路径穿越与超大读取。"""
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
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise PresetValidationError(f"不是独立常规文件：{path.name}")
        fd = os.open(path, flags)
    except (OSError, RuntimeError) as exc:
        raise PresetValidationError(f"无法打开文件：{path.name}") from exc

    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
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
        )
        media_type = _validate_avatar_image_bytes(data, filename=item.file, origin=origin)
        digest = hashlib.sha256(data).hexdigest()[:16]
        if digest != item.digest:
            return None
    except PresetValidationError:
        return None
    return data, media_type, group.origin, digest
