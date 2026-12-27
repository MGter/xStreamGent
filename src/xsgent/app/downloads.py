"""下载：把一个路径解析成工作区里的文件或目录，目录打成 zip。三个前端共用。

- ``locate``：一批写法里哪些是工作区里真实存在的文件或目录；``mentioned`` 从对话历史里找；
- ``plan``：下载前确认一个路径能不能下、有多大（目录要先数一遍，超限就拒绝）；
- ``zip_chunks``：把 ``plan`` 得到的目录内容流式打成 zip（网页边打包边发）；
- ``materialize``：落成本机上的一个文件，给只会发文件的 sz 用（TUI 与行模式）。

工作区之外的东西一律不给：软链接解析后落到外面的也算。本机工作区看磁盘，远程工作区
（``--remote`` / ``/remote``）问宿主；远端只支持单个文件，目录请在终端里打包后再下载。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import tempfile
import time
import zipfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xsgent.remote.active import workspace_for

MAX_FOLDER_FILES = 20_000
MAX_FOLDER_BYTES = 2 * 1024**3
REMOTE_FILE_LIMIT = 32 * 1024 * 1024  # 远端文件整份走 JSON 协议，太大的请用 scp
MAX_MENTIONS = 200  # 一次确认的路径数上限
_MAX_MENTION_CHARS = 512
_SKIPPED_FOLDERS = frozenset({".git"})  # 版本库元数据不进压缩包：体积大，下载的人也用不上
_CHUNK = 256 * 1024
_ZIP64_THRESHOLD = 2 * 1024**3
# 已经压缩过的格式：再认真压一遍白费时间
_PRECOMPRESSED_SUFFIXES = frozenset(
    {
        ".zip", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".7z", ".rar", ".jar", ".whl",
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".heic",
        ".mp3", ".aac", ".ogg", ".opus", ".flac", ".m4a",
        ".mp4", ".m4v", ".mkv", ".mov", ".webm", ".avi", ".ts", ".flv",
        ".pdf", ".docx", ".xlsx", ".pptx", ".woff", ".woff2",
    }
)  # fmt: skip
_SINGLE_FILE_TOOLS = frozenset({"read_file", "write_file", "edit_file", "multi_edit"})
_INLINE_CODE = re.compile(r"`([^`\n]{1,300})`")
_LINK_TARGET = re.compile(r"\]\(([^)\s]{1,300})\)")
_LINE_SUFFIX = re.compile(r"(?::\d+(?:[:-]\d+)?|#L\d+(?:-L?\d+)?)$")
_TRAILING = ".,;:!?)]}>，。；：！？）】》、"


class DownloadError(ValueError):
    """不能下载的原因，文字直接给用户看。"""


@dataclass(frozen=True)
class Entry:
    """压缩包里的一项；``source`` 为 None 表示空目录。"""

    name: str  # 包内路径，以下载的目录名开头
    source: Path | None
    size: int = 0


@dataclass(frozen=True)
class Plan:
    """一次下载：要给浏览器的文件名，以及文件本身或目录里的全部内容。"""

    path: Path
    relative: str  # 相对工作区的路径；工作区根为空串
    name: str  # 保存时的文件名（目录是 ``<目录名>.zip``）
    folder: bool
    size: int
    files: int = 1
    entries: tuple[Entry, ...] = field(default=(), repr=False)

    def summary(self) -> dict[str, object]:
        return {
            "path": self.relative,
            "name": self.name,
            "folder": self.folder,
            "size": self.size,
            "files": self.files,
        }


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _inside(root: Path, text: str) -> Path | None:
    """把浏览器给的相对或绝对路径拼到工作区；字面上就越界的返回 None。"""
    path = Path(os.path.normpath(root / text))
    return path if path.is_relative_to(root) else None


def _label(relative: Path) -> str:
    text = relative.as_posix()
    return "" if text == "." else text


def _resolve(root: Path, text: str) -> tuple[Path, str, bool, int] | None:
    """(规范路径, 相对工作区的路径, 是否目录, 文件大小)。

    不存在、不是普通文件或目录、越出工作区（含软链接指到外面）时返回 None。
    """
    path = _inside(root, text)
    if path is None:
        return None
    workspace = workspace_for(root)
    if workspace is not None:
        info = workspace.stat(path)
        if info is None or not (info[2] or info[3]):
            return None
        return path, _label(path.relative_to(root)), bool(info[3]), 0 if info[3] else info[1]
    try:
        real_root = root.resolve()
        target = path.resolve(strict=True)
        if not target.is_relative_to(real_root):
            return None
        status = target.stat()
    except OSError:
        return None
    relative = _label(target.relative_to(real_root))
    if stat.S_ISDIR(status.st_mode):
        return target, relative, True, 0
    return (target, relative, False, status.st_size) if stat.S_ISREG(status.st_mode) else None


def _mention_variants(text: str, *, local: bool) -> Iterator[str]:
    """对话里的写法 → 可能的路径：去掉引号、``file://``、行号后缀和句末标点。"""
    cleaned = text.strip().strip("`'\"").removeprefix("file://")
    if local and cleaned.startswith("~"):
        cleaned = os.path.expanduser(cleaned)
    seen: set[str] = set()
    for candidate in (
        cleaned,
        _LINE_SUFFIX.sub("", cleaned),
        _LINE_SUFFIX.sub("", cleaned.rstrip(_TRAILING)),
    ):
        if candidate and candidate not in seen:
            seen.add(candidate)
            yield candidate


def _plausible(text: str, *, strict: bool) -> bool:
    """先按字面筛掉明显不是路径的写法，免得为每个标识符去碰磁盘（远端是一次往返）。"""
    if not text or len(text) > _MAX_MENTION_CHARS or "://" in text.removeprefix("file://"):
        return False
    if any(ord(char) < 32 for char in text) or text.startswith("-"):
        return False
    return not strict or "/" in text or "." in text.strip(".")


def locate(root: Path, mentions: Sequence[object]) -> dict[str, dict[str, object]]:
    """对话里提到的写法 → 工作区里对应的文件或目录；找不到的不在结果里。"""
    remote = workspace_for(root) is not None
    found: dict[str, dict[str, object]] = {}
    for mention in list(dict.fromkeys(mentions))[:MAX_MENTIONS]:
        if not isinstance(mention, str) or not _plausible(mention, strict=remote):
            continue
        for candidate in _mention_variants(mention, local=not remote):
            resolved = _resolve(root, candidate)
            if resolved is None:
                continue
            _, relative, folder, size = resolved
            if relative:  # 工作区根本身不算：“.”、“/” 这类写法太容易误中
                found[mention] = {"path": relative, "folder": folder, "size": size}
            break
    return found


def file_argument(name: str, arguments: str) -> str | None:
    """读写单个文件的工具调用（read_file / write_file / edit_file）里的路径；其余返回 None。"""
    if name not in _SINGLE_FILE_TOOLS:
        return None
    try:
        parsed = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return None
    path = parsed.get("path") if isinstance(parsed, dict) else None
    return path if isinstance(path, str) and path else None


def mentioned(root: Path, messages: Sequence[Any], *, limit: int = 30) -> list[dict[str, object]]:
    """对话里提到过、现在还在工作区里的文件与目录：最近的回答在前，同一条里按出现顺序。

    来源是助手回答里的行内代码与链接，以及读写文件的工具调用。
    """
    candidates: list[str] = []
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str):
            candidates += _INLINE_CODE.findall(content) + _LINK_TARGET.findall(content)
        for call in message.get("tool_calls") or []:
            function = call.get("function") if isinstance(call, dict) else None
            if isinstance(function, dict):
                path = file_argument(str(function.get("name")), str(function.get("arguments")))
                if path is not None:
                    candidates.append(path)
        if len(candidates) >= MAX_MENTIONS:
            break
    located = locate(root, candidates)
    result: list[dict[str, object]] = []
    seen: set[object] = set()
    for candidate in candidates:
        info = located.get(candidate)
        if info is not None and info["path"] not in seen:
            seen.add(info["path"])
            result.append(info)
    return result[:limit]


def choose(root: Path, messages: Sequence[Any], argument: str) -> tuple[str | None, str]:
    """``/download`` 的参数 → (要下载的路径, 说明文字)。

    不带参数时路径为 None，说明里列出对话中提到的文件；参数是序号时取列表里对应的一项。
    """
    argument = argument.strip()
    if argument and not argument.isdigit():
        return argument, ""
    items = mentioned(root, messages)
    if argument:
        index = int(argument)
        if 1 <= index <= len(items):
            return str(items[index - 1]["path"]), ""
        return None, f"没有第 {index} 项：对话里提到的文件共 {len(items)} 个（/download 查看）"
    if not items:
        return None, "对话里还没有提到工作区里的文件。用法：/download <路径>（目录会打成 zip）"
    lines = []
    for number, item in enumerate(items, start=1):
        size = item["size"]
        note = (
            "目录，打成 zip"
            if item["folder"]
            else format_size(size if isinstance(size, int) else 0)
        )
        lines.append(f"  {number}. {item['path']}（{note}）")
    return None, "对话里提到的文件，用 /download <序号或路径> 下载：\n" + "\n".join(lines)


def _scan(top: Path, name: str) -> tuple[list[Entry], int]:
    """列出目录里要打包的东西：不跟软链接，跳过 .git 与设备、管道等特殊文件；超限即停。"""
    entries: list[Entry] = []
    total = files = 0
    pending: list[tuple[Path, str]] = [(top, name)]
    while pending:
        folder, prefix = pending.pop()
        try:
            children = list(os.scandir(folder))
        except OSError:
            continue  # 没有权限读的子目录：跳过，其余照常
        kept = 0
        for child in children:
            if child.is_symlink() or Path(child.path).is_junction():
                continue
            inner = f"{prefix}/{child.name}"
            if child.is_dir(follow_symlinks=False):
                if child.name not in _SKIPPED_FOLDERS:
                    pending.append((Path(child.path), inner))
                    kept += 1
            elif child.is_file(follow_symlinks=False):
                size = child.stat(follow_symlinks=False).st_size
                entries.append(Entry(inner, Path(child.path), size))
                total += size
                files += 1
                kept += 1
                if files > MAX_FOLDER_FILES or total > MAX_FOLDER_BYTES:
                    raise DownloadError(
                        f"目录太大（超过 {MAX_FOLDER_FILES} 个文件或 "
                        f"{format_size(MAX_FOLDER_BYTES)}），请选小一点的子目录，"
                        "或在终端里打包后下载"
                    )
        if not kept:
            entries.append(Entry(prefix + "/", None))
    entries.sort(key=lambda entry: entry.name)
    return entries, total


def plan(root: Path, text: str) -> Plan:
    """确认 ``text`` 可以下载并给出内容清单；不行时抛 DownloadError。"""
    if _inside(root, text) is None:
        raise DownloadError("路径超出工作区")
    resolved = _resolve(root, text)
    if resolved is None:
        raise DownloadError(f"工作区里没有这个文件或目录：{text or '.'}")
    target, relative, folder, size = resolved
    remote = workspace_for(root) is not None
    if not folder:
        if remote and size > REMOTE_FILE_LIMIT:
            raise DownloadError(f"远端文件超过 {format_size(REMOTE_FILE_LIMIT)}，请用 scp 下载")
        return Plan(target, relative, target.name, False, size)
    if remote:
        raise DownloadError("远程工作区暂不支持打包下载目录，请在终端里打包成一个文件后再下载")
    name = target.name or "workspace"
    entries, total = _scan(target, name)
    files = sum(1 for entry in entries if entry.source is not None)
    if not files:
        raise DownloadError("目录是空的，没有可下载的文件")
    return Plan(target, relative, f"{name}.zip", True, total, files, tuple(entries))


class _Sink:
    """zipfile 只管往里写；写满一块就交给生成器发出去，内存里不留整个压缩包。"""

    def __init__(self) -> None:
        self._parts: list[bytes] = []
        self.size = 0

    def write(self, data: bytes) -> int:
        self._parts.append(bytes(data))
        self.size += len(data)
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        data = b"".join(self._parts)
        self._parts.clear()
        self.size = 0
        return data


def _set_level(info: zipfile.ZipInfo, level: int) -> None:
    """单项的压缩级别：3.13 起是公开属性，之前只有同名的内部字段。"""
    name = "compress_level" if hasattr(info, "compress_level") else "_compresslevel"
    setattr(info, name, level)


def zip_chunks(entries: Sequence[Entry]) -> Iterator[bytes]:
    """流式生成 zip；打包途中读不了的文件跳过（列清单之后被删、没有权限）。

    一律用 deflate：边写边发时条目大小写在数据之后，“只存不压”的条目有些解压工具
    （macOS 自带的归档实用工具）读不了。已经压缩过的格式用最低级别，省下 CPU。
    """
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED) as archive:  # type: ignore[arg-type]
        for entry in entries:
            if entry.source is None:
                folder = zipfile.ZipInfo(entry.name, time.localtime()[:6])
                folder.external_attr = (0o40755 << 16) | 0x10
                archive.writestr(folder, b"")
                continue
            try:
                info = zipfile.ZipInfo.from_file(entry.source, entry.name, strict_timestamps=False)
                source = entry.source.open("rb")
            except OSError:
                continue
            info.compress_type = zipfile.ZIP_DEFLATED
            if entry.source.suffix.lower() in _PRECOMPRESSED_SUFFIXES:
                _set_level(info, 1)
            # 很大的条目必须在写头之前就声明 zip64；其余保持普通格式，兼容性最好
            large = entry.size >= _ZIP64_THRESHOLD
            with source, archive.open(info, "w", force_zip64=large) as target:
                while True:
                    try:
                        chunk = source.read(_CHUNK)
                    except OSError:
                        break
                    if not chunk:
                        break
                    target.write(chunk)
                    if sink.size >= _CHUNK:
                        yield sink.take()
            if sink.size >= _CHUNK:
                yield sink.take()
    if sink.size:
        yield sink.take()


@contextlib.contextmanager
def materialize(root: Path, item: Plan) -> Iterator[Path]:
    """把一次下载落成本机上的一个文件：目录先打成临时 zip，远端文件先取回来；用完即删。"""
    workspace = workspace_for(root)
    if not item.folder and workspace is None:
        yield item.path
        return
    with tempfile.TemporaryDirectory(prefix="xsgent-download-") as folder:
        target = Path(folder) / item.name
        if item.folder:
            with target.open("wb") as stream:
                for chunk in zip_chunks(item.entries):
                    stream.write(chunk)
        else:
            assert workspace is not None
            target.write_bytes(workspace.read_bytes(item.path, item.size))
        yield target
