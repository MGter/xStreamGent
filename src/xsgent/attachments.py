"""附件与多模态用户消息工具：图片校验/缩放、文件附件封装、历史回放拆解与纯文本降级。

会话里用户消息始终沿用 OpenAI Chat Completions 形状：
- 纯文本：``{"role": "user", "content": "..."}``
- 含图片：``{"role": "user", "content": [{"type": "text", "text": "..."},
  {"type": "image_url", "image_url": {"url": "data:image/...;base64,..."}}]}``

不向 ``image_url`` 或分段对象里写入非标准扩展字段，以免严格的服务端拒绝请求。
"""

from __future__ import annotations

import base64
import mimetypes
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal

from xsgent.protocols._convert import (
    normalize_image_data_uri,
    parse_data_uri,
    probe_image_size,
)

# 原始图片上传体积上限（缩放压缩前）
MAX_IMAGE_BYTES = 20 * 1024 * 1024
# 单条消息允许携带的附件数量上限
MAX_ATTACHMENTS_PER_MESSAGE = 10
# 非图片小文本文件直接内联到消息正文的大小上限
MAX_INLINE_TEXT_BYTES = 64 * 1024
# 外部大文件/二进制文件复制到会话上传目录的上限
MAX_EXTERNAL_COPY_BYTES = 50 * 1024 * 1024
# 单张图片在上下文预算估算里的占位 Token（避免把 base64 字符串当正文算成几十万 Token）
IMAGE_ESTIMATED_TOKENS = 1000

SUPPORTED_IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
_SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

AttachmentKind = Literal["image", "file"]
UserContent = str | list[dict[str, Any]]


@dataclass(frozen=True)
class Attachment:
    """一条待发送或已解析的用户附件（图片或文件）。"""

    name: str
    media_type: str
    kind: AttachmentKind
    data_url: str | None = None
    path: str | None = None
    size: int = 0
    width: int | None = None
    height: int | None = None
    text_content: str | None = None
    upload_name: str | None = None

    def summary(self) -> str:
        """给 UI 展示的简短标签。"""
        size_text = format_size(self.size) if self.size > 0 else ""
        if self.kind == "image":
            dims = f"{self.width}×{self.height}" if self.width and self.height else ""
            meta = " · ".join(part for part in (dims, size_text) if part)
            return f"{self.name} ({meta})" if meta else self.name
        return f"{self.name} ({size_text})" if size_text else self.name

    def payload(self) -> dict[str, Any]:
        """可序列化的摘要（不回传整段大图 dataUrl 时用于列表/暂存区）。"""
        data: dict[str, Any] = {
            "name": self.name,
            "mediaType": self.media_type,
            "kind": self.kind,
            "size": self.size,
        }
        if self.width is not None:
            data["width"] = self.width
        if self.height is not None:
            data["height"] = self.height
        if self.path is not None:
            data["path"] = self.path
        if self.data_url is not None:
            data["dataUrl"] = self.data_url
        if self.upload_name is not None:
            data["uploadName"] = self.upload_name
        return data


def format_size(num_bytes: int) -> str:
    """字节数 → 易读文本（B / KB / MB）。"""
    value = float(max(0, num_bytes))
    if value < 1024:
        return f"{int(value)} B"
    for unit in ("KB", "MB", "GB"):
        value /= 1024.0
        if value < 1024.0 or unit == "GB":
            return f"{value:.1f} {unit}"
    return f"{value:.1f} GB"


def _clean_filename(name: str, fallback: str = "attachment") -> str:
    cleaned = _SAFE_NAME_RE.sub("_", (name or "").strip()).strip(". ")
    return cleaned[:120] or fallback


def sniff_image_media_type(data: bytes) -> str | None:
    """根据文件头魔数识别 PNG / JPEG / GIF / WebP；非上述格式返回 None。"""
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def is_image_path(path: Path) -> bool:
    """按扩展名快速判断是否可能是图片文件。"""
    return path.suffix.lower() in IMAGE_EXTENSIONS


def is_multimodal_content(content: Any) -> bool:
    """判断消息 content 是否含图片分段。"""
    if not isinstance(content, list):
        return False
    return any(
        isinstance(part, Mapping) and part.get("type") == "image_url" for part in content
    )


def _decode_data_url(data_url: str) -> tuple[str, bytes]:
    parsed = parse_data_uri(data_url)
    if parsed is None:
        raise ValueError("图片数据格式不合法，需要 base64 data URI")
    declared_type, b64_payload = parsed
    try:
        raw = base64.b64decode(b64_payload, validate=False)
    except Exception as exc:
        raise ValueError("图片 base64 解码失败") from exc
    if not raw:
        raise ValueError("图片内容为空")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError(
            f"图片过大（{format_size(len(raw))}），单张上限 {format_size(MAX_IMAGE_BYTES)}"
        )
    return declared_type.lower(), raw


def _build_image_attachment(
    raw: bytes,
    *,
    name: str,
    declared_type: str | None = None,
    path: str | None = None,
) -> Attachment:
    if not raw:
        raise ValueError("图片内容为空")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError(
            f"图片过大（{format_size(len(raw))}），单张上限 {format_size(MAX_IMAGE_BYTES)}"
        )
    sniffed = sniff_image_media_type(raw)
    media_type = sniffed or (
        declared_type.lower()
        if declared_type and declared_type.lower() in SUPPORTED_IMAGE_TYPES
        else None
    )
    if media_type is None:
        raise ValueError(
            f"不支持的图片格式：{declared_type or '未知'}（仅支持 PNG / JPEG / GIF / WebP）"
        )
    encoded = base64.b64encode(raw).decode("ascii")
    raw_url = f"data:{media_type};base64,{encoded}"
    normalized = normalize_image_data_uri(raw_url)
    final_type = media_type
    final_bytes = raw
    parsed = parse_data_uri(normalized)
    if parsed is not None:
        final_type = parsed[0].lower()
        if normalized != raw_url:
            try:
                final_bytes = base64.b64decode(parsed[1], validate=False)
            except Exception:
                final_bytes = raw
    size_pair = probe_image_size(final_bytes)
    width, height = size_pair if size_pair is not None else (None, None)
    ext = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/gif": ".gif",
        "image/webp": ".webp",
    }.get(final_type, ".img")
    safe_name = _clean_filename(name, f"image{ext}")
    return Attachment(
        name=safe_name,
        media_type=final_type,
        kind="image",
        data_url=normalized,
        path=path,
        size=len(final_bytes),
        width=width,
        height=height,
    )


def attachment_from_data_url(data_url: str, *, name: str = "image.png") -> Attachment:
    """从浏览器粘贴/选择的 data URI 构造图片附件（校验魔数、大小并做必要缩放压缩）。"""
    declared_type, raw = _decode_data_url(data_url)
    return _build_image_attachment(raw, name=name, declared_type=declared_type)


def save_uploaded_attachment(
    uploads_dir: Path,
    name: str,
    raw: bytes,
    *,
    root: Path | None = None,
) -> Attachment:
    """把 Web 上传的原始字节原子写入会话上传目录，并返回带 ``upload_name`` 的附件对象。"""
    if len(raw) > MAX_EXTERNAL_COPY_BYTES:
        raise ValueError(
            f"文件过大（{format_size(len(raw))}），上限 {format_size(MAX_EXTERNAL_COPY_BYTES)}"
        )
    base_name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    dest = _unique_copy_target(uploads_dir, base_name)
    with NamedTemporaryFile(dir=dest.parent, mode="wb", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(raw)
            stream.close()
            os.replace(temp, dest)
        finally:
            temp.unlink(missing_ok=True)
    try:
        attachment = attachment_from_path(dest, root=root)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return replace(attachment, upload_name=dest.name)


def attachment_from_dict(
    raw: Mapping[str, Any],
    *,
    uploads_dir: Path | None = None,
    root: Path | None = None,
) -> Attachment:
    """从 WebSocket / JSON 字典构造图片或已上传文件附件。"""
    data_url = raw.get("dataUrl") or raw.get("data_url") or raw.get("url")
    raw_upload_name = raw.get("uploadName") or raw.get("upload_name")
    has_data_url = isinstance(data_url, str) and bool(data_url.strip())
    is_file = raw.get("kind") == "file" or (
        isinstance(raw_upload_name, str) and bool(raw_upload_name.strip()) and not has_data_url
    )
    if is_file:
        if uploads_dir is None:
            raise ValueError("缺少上传目录，无法解析文件附件")
        upload_name = raw_upload_name.strip() if isinstance(raw_upload_name, str) else ""
        if (
            not upload_name
            or "/" in upload_name
            or "\\" in upload_name
            or ".." in upload_name
            or "\x00" in upload_name
            or Path(upload_name).name != upload_name
        ):
            raise ValueError("附件文件名不合法")
        resolved_dir = uploads_dir.resolve()
        target = (resolved_dir / upload_name).resolve()
        if target.parent != resolved_dir or not target.is_file():
            raise ValueError("找不到已上传的附件文件")
        attachment = attachment_from_path(target, root=root)
        raw_name = raw.get("name")
        display_name = (
            _clean_filename(raw_name, attachment.name)
            if isinstance(raw_name, str) and raw_name.strip()
            else attachment.name
        )
        return replace(attachment, name=display_name, upload_name=upload_name)
    if not isinstance(data_url, str) or not data_url.strip():
        raise ValueError("附件缺少图片数据")
    raw_name = raw.get("name")
    name = str(raw_name).strip() if isinstance(raw_name, str) and raw_name.strip() else "image.png"
    return attachment_from_data_url(data_url.strip(), name=name)


def _unique_copy_target(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    safe_name = _clean_filename(name, "file")
    candidate = directory / safe_name
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for index in range(2, 1000):
        alt = directory / f"{stem}_{index}{suffix}"
        if not alt.exists():
            return alt
    return directory / f"{stem}_{id(name)}{suffix}"


def _try_read_utf8_text(path: Path, size: int) -> str | None:
    if size > MAX_INLINE_TEXT_BYTES:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def attachment_from_path(
    path: Path,
    *,
    root: Path | None = None,
    session_uploads_dir: Path | None = None,
) -> Attachment:
    """从本机路径读取图片或文件附件。

    - 图片（按魔数或扩展名识别）：读取并归一化为 ``data:image/...;base64,...``。
    - 非图片文件：小 UTF-8 文本文件直接内联；若在工作区内记录相对路径；
      工作区外的较大/二进制文件若提供了 ``session_uploads_dir`` 则复制一份便于工具访问。
    """
    target = path.expanduser()
    if not target.exists():
        raise ValueError(f"文件不存在：{path}")
    if not target.is_file():
        raise ValueError(f"不是普通文件：{path}")
    resolved = target.resolve()
    stat = resolved.stat()
    size = stat.st_size
    name = resolved.name

    # 先读一小段魔数判断是否图片（覆盖无扩展名或扩展名不准确的图片）
    with resolved.open("rb") as stream:
        head = stream.read(16)
    sniffed = sniff_image_media_type(head)
    if sniffed is not None or is_image_path(resolved):
        if size > MAX_IMAGE_BYTES:
            raise ValueError(
                f"图片过大（{format_size(size)}），单张上限 {format_size(MAX_IMAGE_BYTES)}"
            )
        raw = resolved.read_bytes()
        rel_path = str(resolved)
        if root is not None and resolved.is_relative_to(root.resolve()):
            rel_path = resolved.relative_to(root.resolve()).as_posix()
        guessed, _ = mimetypes.guess_type(name)
        return _build_image_attachment(
            raw,
            name=name,
            declared_type=sniffed or guessed,
            path=rel_path,
        )

    # 非图片文件
    guessed, _ = mimetypes.guess_type(name)
    media_type = guessed or "application/octet-stream"
    in_workspace = root is not None and resolved.is_relative_to(root.resolve())
    display_path = (
        resolved.relative_to(root.resolve()).as_posix()
        if in_workspace and root is not None
        else str(resolved)
    )
    text_content = _try_read_utf8_text(resolved, size)
    if (
        not in_workspace
        and text_content is None
        and session_uploads_dir is not None
        and size <= MAX_EXTERNAL_COPY_BYTES
    ):
        dest = _unique_copy_target(session_uploads_dir, name)
        shutil.copy2(resolved, dest)
        display_path = str(dest)
    return Attachment(
        name=name,
        media_type=media_type,
        kind="file",
        path=display_path,
        size=size,
        text_content=text_content,
    )


def attachment_display_dict(attachment: Attachment) -> dict[str, Any]:
    """供前端气泡展示的文件附件轻量元数据。"""
    data: dict[str, Any] = {
        "name": attachment.name,
        "size": attachment.size,
        "sizeText": format_size(attachment.size) if attachment.size > 0 else "",
        "mediaType": attachment.media_type,
        "inline": attachment.text_content is not None,
        "path": attachment.path or "",
        "uploadName": attachment.upload_name or "",
    }
    return data


_FILE_BLOCK_RE = re.compile(
    r"\[附件文件：(?P<header>[^\]\n]+)\](?:\n```\n[\s\S]*?\n```)?",
)
_SIZE_TAIL_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:B|KB|MB|GB)$")


def _parse_file_header(header: str, *, session_id: str = "") -> dict[str, Any]:
    raw = header.strip()
    raw = raw.removesuffix("，请按需使用工具读取或分析").strip()
    name = raw
    path = ""
    size_text = ""
    if raw.endswith("）") and "（" in raw:
        idx = raw.rfind("（")
        name = raw[:idx].strip() or raw
        meta = raw[idx + 1 : -1].strip()
        if meta.startswith("路径："):
            rest = meta.removeprefix("路径：").strip()
            if "，" in rest:
                maybe_path, maybe_size = rest.rsplit("，", 1)
                if _SIZE_TAIL_RE.fullmatch(maybe_size.strip()):
                    path = maybe_path.strip()
                    size_text = maybe_size.strip()
                else:
                    path = rest
            else:
                path = rest
        elif _SIZE_TAIL_RE.fullmatch(meta):
            size_text = meta
    upload_name = ""
    if path:
        p = Path(path)
        if p.parent.parent.name == "uploads" and (
            not session_id or p.parent.name == session_id
        ):
            upload_name = p.name
    return {
        "name": name,
        "path": path,
        "sizeText": size_text,
        "uploadName": upload_name,
    }


def extract_file_attachments(
    text: str, *, session_id: str = ""
) -> tuple[str, list[dict[str, Any]]]:
    """从用户消息文本中剥离 ``[附件文件：...]`` 块，返回 ``(纯净用户文本, 文件列表)``。"""
    if "[附件文件：" not in text:
        return text, []
    files: list[dict[str, Any]] = []
    parts: list[str] = []
    cursor = 0
    for match in _FILE_BLOCK_RE.finditer(text):
        parts.append(text[cursor : match.start()])
        cursor = match.end()
        info = _parse_file_header(match.group("header"), session_id=session_id)
        info["inline"] = match.group(0).endswith("\n```")
        files.append(info)
    parts.append(text[cursor:])
    cleaned = re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()
    return cleaned, files


def _format_file_block(attachment: Attachment) -> str:
    size_part = f"，{format_size(attachment.size)}" if attachment.size > 0 else ""
    path_part = f"（路径：{attachment.path}{size_part}）" if attachment.path else (
        f"（{format_size(attachment.size)}）" if attachment.size > 0 else ""
    )
    if attachment.text_content is not None:
        return (
            f"[附件文件：{attachment.name}{path_part}]\n"
            f"```\n{attachment.text_content}\n```"
        )
    return f"[附件文件：{attachment.name}{path_part}，请按需使用工具读取或分析]"


def build_user_content(text: str, attachments: Sequence[Attachment] = ()) -> UserContent:
    """将用户输入文本与附件列表拼装为 OpenAI Chat Completions 消息 content。

    无附件时原样返回 ``str``，保持与纯文本历史完全一致。
    """
    if not attachments:
        return text
    file_blocks = [_format_file_block(item) for item in attachments if item.kind == "file"]
    image_items = [item for item in attachments if item.kind == "image" and item.data_url]
    text_pieces: list[str] = []
    if text:
        text_pieces.append(text)
    text_pieces.extend(file_blocks)
    combined_text = "\n\n".join(piece for piece in text_pieces if piece)
    if not image_items:
        return combined_text
    parts: list[dict[str, Any]] = []
    if combined_text:
        parts.append({"type": "text", "text": combined_text})
    for item in image_items:
        parts.append({"type": "image_url", "image_url": {"url": item.data_url}})
    return parts


def extract_message_parts(content: Any) -> tuple[str, list[str]]:
    """把消息 content 拆成 ``(纯文本, [图片 URL 列表])``。"""
    if isinstance(content, str):
        return content, []
    if not isinstance(content, Sequence):
        return "", []
    texts: list[str] = []
    images: list[str] = []
    for part in content:
        if isinstance(part, str):
            if part:
                texts.append(part)
        elif isinstance(part, Mapping):
            part_type = part.get("type")
            if part_type == "image_url":
                image = part.get("image_url")
                url = image.get("url") if isinstance(image, Mapping) else image
                if isinstance(url, str) and url.strip():
                    images.append(url.strip())
            elif isinstance(part.get("text"), str) and part["text"]:
                texts.append(part["text"])
    return "\n".join(texts), images


def content_plain_text(content: Any, *, image_placeholder: str = "[图片]") -> str:
    """提取消息的可读文本，并把图片块替换成简短占位（绝不展开 base64）。"""
    text, images = extract_message_parts(content)
    if not images:
        return text
    suffix = " ".join(image_placeholder for _ in images)
    if text.strip():
        return f"{text}\n{suffix}"
    return suffix


def replace_images_for_text_model(
    content: Any,
    *,
    model: str = "",
) -> tuple[Any, int]:
    """当目标模型明确不支持识图时，将图片块降级为可读占位文本。"""
    if not is_multimodal_content(content):
        return content, 0
    note = (
        f"[图片：当前模型 {model} 不支持识图，已省略]"
        if model
        else "[图片：当前模型不支持识图，已省略]"
    )
    text, images = extract_message_parts(content)
    placeholders = "\n".join(note for _ in images)
    combined = f"{text}\n{placeholders}" if text.strip() else placeholders
    return combined, len(images)
