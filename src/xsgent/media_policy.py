"""图像与媒体上传预处理策略（L0，无上层依赖）。"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class MediaSettings(BaseModel):
    """图像附件缩放、压缩与非视觉模型降级策略（对应 config.toml `[media]`）。"""

    model_config = ConfigDict(frozen=True)

    max_dimension: int = Field(default=1568, ge=256, le=4096)
    quality: int = Field(default=85, ge=30, le=100)
    format: Literal["webp", "jpeg", "png", "original"] = "webp"
    max_images_per_turn: int = Field(default=6, ge=1, le=20)
    max_image_bytes: int = Field(default=5 * 1024 * 1024, ge=65536, le=20 * 1024 * 1024)
    non_vision_policy: Literal["reject", "describe", "strip"] = "reject"


@dataclass(frozen=True)
class ImageBatchDecision:
    allowed: bool
    action: Literal["send", "describe", "strip", "reject"]
    reason: str = ""
    accepted_count: int = 0


def evaluate_image_batch(
    image_sizes: list[int],
    settings: MediaSettings,
    *,
    model_supports_vision: bool,
) -> ImageBatchDecision:
    """按 MediaSettings 校验单轮图像附件配额与非视觉模型策略。"""
    if not image_sizes:
        return ImageBatchDecision(allowed=True, action="send", accepted_count=0)

    if len(image_sizes) > settings.max_images_per_turn:
        return ImageBatchDecision(
            allowed=False,
            action="reject",
            reason=(
                f"单轮最多附带 {settings.max_images_per_turn} 张图片（当前 {len(image_sizes)} 张）"
            ),
            accepted_count=0,
        )

    oversized = [sz for sz in image_sizes if sz > settings.max_image_bytes]
    if oversized:
        limit_mb = settings.max_image_bytes / (1024 * 1024)
        return ImageBatchDecision(
            allowed=False,
            action="reject",
            reason=f"存在超过单张上限（{limit_mb:.1f} MiB）的图片附件",
            accepted_count=0,
        )

    if not model_supports_vision:
        if settings.non_vision_policy == "reject":
            return ImageBatchDecision(
                allowed=False,
                action="reject",
                reason=(
                    "当前模型不支持视觉输入"
                    "（可在 [media].non_vision_policy 设为 describe 或 strip）"
                ),
                accepted_count=0,
            )
        if settings.non_vision_policy == "strip":
            return ImageBatchDecision(
                allowed=True,
                action="strip",
                reason="当前模型不支持视觉输入，已按策略剥离图片附件",
                accepted_count=0,
            )
        return ImageBatchDecision(
            allowed=True,
            action="describe",
            reason="当前模型不支持视觉输入，将由辅助视觉模型转述后注入文本",
            accepted_count=len(image_sizes),
        )

    return ImageBatchDecision(
        allowed=True,
        action="send",
        accepted_count=len(image_sizes),
    )


def prepare_image_bytes(raw: bytes, settings: MediaSettings) -> tuple[bytes, str]:
    """在已安装 Pillow 时按 max_dimension/format/quality 缩放重编码；缺库时原样返回。"""
    if settings.format == "original":
        return raw, "application/octet-stream"
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return raw, "application/octet-stream"

    with Image.open(BytesIO(raw)) as img:
        width, height = img.size
        max_side = max(width, height)
        if max_side > settings.max_dimension:
            scale = settings.max_dimension / float(max_side)
            img = img.resize(
                (max(1, int(width * scale)), max(1, int(height * scale))),
                Image.Resampling.LANCZOS,
            )
        if settings.format == "jpeg" and img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        buf = BytesIO()
        fmt = settings.format.upper()
        save_kwargs: dict[str, object] = {}
        if fmt in ("WEBP", "JPEG"):
            save_kwargs["quality"] = settings.quality
        img.save(buf, format=fmt, **save_kwargs)
        mime = f"image/{settings.format}"
        return buf.getvalue(), mime
