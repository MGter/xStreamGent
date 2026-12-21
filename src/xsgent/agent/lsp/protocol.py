"""LSP 基础协议：JSON-RPC 2.0 消息 + ``Content-Length`` 头分帧，以及 URI / 位置换算。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

HEADER_ENCODING = "ascii"
MAX_MESSAGE_BYTES = 64 * 1024 * 1024  # 单条消息上限，防止异常头导致一次读入过多


class ProtocolError(Exception):
    """收到格式不对的消息（缺 Content-Length、JSON 解析失败等）。"""


def encode_message(message: dict[str, Any]) -> bytes:
    """把一条 JSON-RPC 消息编码成带 ``Content-Length`` 头的字节串。"""
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode(HEADER_ENCODING)
    return header + body


async def read_message(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    """读一条消息；对端关闭（EOF）返回 None，格式错误抛 ProtocolError。"""
    length: int | None = None
    while True:
        line = await reader.readline()
        if not line:
            return None  # 流结束
        text = line.decode(HEADER_ENCODING, errors="replace").strip()
        if not text:
            if length is None:
                continue  # 消息之间多余的空行
            break  # 头部结束
        name, _, value = text.partition(":")
        if name.strip().lower() == "content-length":
            try:
                length = int(value.strip())
            except ValueError as exc:
                raise ProtocolError(f"无效的 Content-Length：{value!r}") from exc
    if length < 0 or length > MAX_MESSAGE_BYTES:
        raise ProtocolError(f"消息长度超出范围：{length}")
    try:
        body = await reader.readexactly(length)
    except asyncio.IncompleteReadError:
        return None
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"消息不是合法 JSON：{exc}") from exc
    if not isinstance(message, dict):
        raise ProtocolError("消息必须是 JSON 对象")
    return message


def path_to_uri(path: Path) -> str:
    return path.resolve().as_uri()


def uri_to_path(uri: str) -> Path:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return Path(uri)
    path = unquote(parsed.path)
    # Windows：file:///C:/x → /C:/x，去掉开头的斜杠
    if len(path) >= 3 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return Path(path)


def utf16_column(line: str, column: int) -> int:
    """字符列号（0 起）→ LSP 默认的 UTF-16 码元列号。"""
    prefix = line[:column]
    return len(prefix.encode("utf-16-le")) // 2


def char_column(line: str, utf16: int) -> int:
    """UTF-16 码元列号 → 字符列号（0 起）。"""
    units = 0
    for index, char in enumerate(line):
        if units >= utf16:
            return index
        units += 2 if ord(char) > 0xFFFF else 1
    return len(line)
