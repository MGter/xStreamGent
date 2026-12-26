"""``[storage]`` 段配置：压缩 codec 偏好、封存阈值。"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from xsgent.paths import xsgent_home

DEFAULT_COMPRESSION = "auto"
DEFAULT_SEAL_BYTES = 1024 * 1024  # 活跃段完整行超过 1 MiB 时封存
DEFAULT_SEAL_HARD_BYTES = 8 * 1024 * 1024  # 长回合中途的强制封存阈值
VALID_COMPRESSION = ("auto", "zstd", "gzip", "off")


@dataclass(frozen=True, slots=True)
class StorageSettings:
    """会话日志存储配置（[storage] 段）。"""

    compression: str = DEFAULT_COMPRESSION
    seal_bytes: int = DEFAULT_SEAL_BYTES
    seal_hard_bytes: int = DEFAULT_SEAL_HARD_BYTES


def _positive_int(value: object, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return default
    return value


def load_storage_settings(path: Path | None = None) -> StorageSettings:
    """读取 config.toml 的 [storage] 段；缺失或非法值静默回退默认值。"""
    cfg_path = path if path is not None else xsgent_home() / "config.toml"
    try:
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return StorageSettings()
    table = data.get("storage")
    if not isinstance(table, dict):
        return StorageSettings()
    raw_compression = table.get("compression", DEFAULT_COMPRESSION)
    compression = (
        raw_compression.strip().lower()
        if isinstance(raw_compression, str)
        and raw_compression.strip().lower() in VALID_COMPRESSION
        else DEFAULT_COMPRESSION
    )
    seal_bytes = _positive_int(table.get("seal_bytes"), DEFAULT_SEAL_BYTES)
    seal_hard_bytes = _positive_int(table.get("seal_hard_bytes"), DEFAULT_SEAL_HARD_BYTES)
    if seal_hard_bytes < seal_bytes:
        seal_hard_bytes = seal_bytes
    return StorageSettings(
        compression=compression,
        seal_bytes=seal_bytes,
        seal_hard_bytes=seal_hard_bytes,
    )
