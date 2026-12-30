"""Web 端常见文件预览辅助：类型识别、安全内联响应头、压缩包清单、LibreOffice 转 PDF。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tarfile
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from xsgent.agent.process_runtime import terminate_process_tree
from xsgent.logs import get_logger
from xsgent.winconsole import hidden_window_kwargs

_log = get_logger(__name__)

SPREADSHEET_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xls", ".xlsb", ".ods"})
CSV_SUFFIXES = frozenset({".csv", ".tsv"})
DOCX_SUFFIXES = frozenset({".docx"})
PPTX_SUFFIXES = frozenset({".pptx"})
OFFICE_CONVERT_SUFFIXES = frozenset({".doc", ".ppt", ".odt", ".odp", ".rtf"})
OFFICE_PDF_SUFFIXES = DOCX_SUFFIXES | PPTX_SUFFIXES | SPREADSHEET_SUFFIXES | OFFICE_CONVERT_SUFFIXES
PDF_SUFFIXES = frozenset({".pdf"})
IMAGE_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
}
SVG_SUFFIXES = frozenset({".svg"})
AUDIO_MIMES: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}
VIDEO_MIMES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}
HTML_SUFFIXES = frozenset({".html", ".htm"})
MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})
ZIP_SUFFIXES = frozenset({".zip", ".whl", ".jar"})
TAR_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar")

# 服务端按纯二进制元数据返回的类型（不经过 files.read 读 1MB 正文）
BINARY_PREVIEW_KINDS = frozenset(
    {"spreadsheet", "docx", "pptx", "office", "pdf", "image", "audio", "video", "archive"}
)

MAX_OFFICE_PDF_BYTES = 50 * 1024 * 1024
OFFICE_PDF_TIMEOUT_SECONDS = 30.0
OFFICE_PDF_MAX_ENTRIES = 20
OFFICE_PDF_MAX_CACHE_BYTES = 200 * 1024 * 1024


class PreviewError(ValueError):
    """可以直接展示给用户的预览错误。"""


def preview_kind(path: Path) -> str | None:
    """按文件名判断 Web 预览器类型；普通源码/文本返回 None。"""
    lower = path.name.lower()
    if lower.endswith(TAR_SUFFIXES):
        return "archive"
    suffix = path.suffix.lower()
    if suffix in ZIP_SUFFIXES:
        return "archive"
    if suffix in SPREADSHEET_SUFFIXES:
        return "spreadsheet"
    if suffix in CSV_SUFFIXES:
        return "csv"
    if suffix in DOCX_SUFFIXES:
        return "docx"
    if suffix in PPTX_SUFFIXES:
        return "pptx"
    if suffix in OFFICE_CONVERT_SUFFIXES:
        return "office"
    if suffix in PDF_SUFFIXES:
        return "pdf"
    if suffix in IMAGE_MIMES:
        return "image"
    if suffix in SVG_SUFFIXES:
        return "svg"
    if suffix in AUDIO_MIMES:
        return "audio"
    if suffix in VIDEO_MIMES:
        return "video"
    if suffix in HTML_SUFFIXES:
        return "html"
    if suffix in MARKDOWN_SUFFIXES:
        return "markdown"
    return None


def inline_response_meta(path: Path) -> tuple[str, bool, str | None]:
    """返回 ``(media_type, inline, csp)``。

    只有无脚本风险的媒体/PDF 允许内联，SVG 与 HTML 强制 ``sandbox`` CSP，避免在 xSgent
    同源执行任意脚本；其余格式一律按附件发送。
    """
    suffix = path.suffix.lower()
    if suffix in PDF_SUFFIXES:
        return "application/pdf", True, "frame-ancestors 'self'; object-src 'self'"
    if suffix in IMAGE_MIMES:
        return (
            IMAGE_MIMES[suffix],
            True,
            "default-src 'none'; img-src 'self'; frame-ancestors 'self'",
        )
    if suffix in SVG_SUFFIXES:
        return (
            "image/svg+xml",
            True,
            "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
            "frame-ancestors 'self'",
        )
    if suffix in HTML_SUFFIXES:
        return (
            "text/html; charset=utf-8",
            True,
            "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
            "frame-ancestors 'self'",
        )
    if suffix in AUDIO_MIMES:
        return (
            AUDIO_MIMES[suffix],
            True,
            "default-src 'none'; media-src 'self'; frame-ancestors 'self'",
        )
    if suffix in VIDEO_MIMES:
        return (
            VIDEO_MIMES[suffix],
            True,
            "default-src 'none'; media-src 'self'; frame-ancestors 'self'",
        )
    return "application/octet-stream", False, None


def _format_zip_time(date_time: tuple[int, int, int, int, int, int]) -> str:
    try:
        return datetime(*date_time).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ""


def _format_epoch(seconds: float) -> str:
    try:
        return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def list_archive(path: Path, *, max_entries: int = 500) -> dict[str, Any]:
    """只读列出压缩包内的文件清单（不解压到磁盘）。"""
    lower = path.name.lower()
    suffix = path.suffix.lower()
    entries: list[dict[str, Any]] = []
    total_size = 0
    total_compressed = 0
    total_entries = 0
    try:
        if suffix in ZIP_SUFFIXES:
            with zipfile.ZipFile(path, "r") as zf:
                for info in zf.infolist():
                    total_entries += 1
                    total_size += info.file_size
                    total_compressed += info.compress_size
                    if len(entries) < max_entries:
                        entries.append(
                            {
                                "name": info.filename,
                                "size": info.file_size,
                                "compressed": info.compress_size,
                                "folder": info.is_dir(),
                                "mtime": _format_zip_time(info.date_time),
                            }
                        )
        elif lower.endswith(TAR_SUFFIXES):
            with tarfile.open(path, "r:*") as tf:
                for member in tf:
                    total_entries += 1
                    if member.isfile():
                        total_size += member.size
                    if len(entries) < max_entries:
                        entries.append(
                            {
                                "name": member.name + ("/" if member.isdir() else ""),
                                "size": member.size if member.isfile() else 0,
                                "compressed": None,
                                "folder": member.isdir(),
                                "mtime": _format_epoch(member.mtime),
                            }
                        )
        else:
            raise PreviewError("暂不支持查看此压缩格式")
    except (zipfile.BadZipFile, tarfile.TarError, OSError, EOFError) as exc:
        raise PreviewError(f"无法读取压缩包：{exc}") from exc
    return {
        "entries": entries,
        "totalEntries": total_entries,
        "totalSize": total_size,
        "totalCompressed": total_compressed if suffix in ZIP_SUFFIXES else None,
        "truncated": total_entries > max_entries,
    }


def find_libreoffice() -> str | None:
    """探测本机 LibreOffice 可执行文件。"""
    return shutil.which("soffice") or shutil.which("libreoffice")


class OfficePdfCache:
    """把本机 Office 文档转为 PDF 供浏览器高保真预览，带 LRU 磁盘缓存与并发限制。"""

    def __init__(self) -> None:
        self._dir: tempfile.TemporaryDirectory[str] | None = None
        self._lock = asyncio.Semaphore(1)
        self._binary = find_libreoffice()
        self._conversions: set[asyncio.Task[Path]] = set()
        self._closing = False

    def available(self) -> bool:
        return self._binary is not None

    def _cache_dir(self) -> Path:
        if self._dir is None:
            self._dir = tempfile.TemporaryDirectory(prefix="xsgent-office-pdf-")
        return Path(self._dir.name)

    def _evict(self, root: Path) -> None:
        files = sorted(
            (p for p in root.glob("*.pdf") if p.is_file()),
            key=lambda p: p.stat().st_mtime_ns,
        )
        total = sum(p.stat().st_size for p in files)
        while files and (len(files) > OFFICE_PDF_MAX_ENTRIES or total > OFFICE_PDF_MAX_CACHE_BYTES):
            victim = files.pop(0)
            size = victim.stat().st_size
            victim.unlink(missing_ok=True)
            total -= size

    async def convert(self, source: Path, mtime_ns: int, size: int) -> Path:
        if self._closing:
            raise PreviewError("服务正在停止")
        task = asyncio.create_task(self._convert(source, mtime_ns, size))
        self._conversions.add(task)
        try:
            return await task
        finally:
            self._conversions.discard(task)

    async def _convert(self, source: Path, mtime_ns: int, size: int) -> Path:
        if self._binary is None:
            raise PreviewError("本机未安装 LibreOffice，无法转换为 PDF 预览")
        if source.suffix.lower() not in OFFICE_PDF_SUFFIXES:
            raise PreviewError("此文件类型不支持服务端 PDF 转换")
        if size > MAX_OFFICE_PDF_BYTES:
            raise PreviewError(
                f"文件过大（超过 {MAX_OFFICE_PDF_BYTES // (1024 * 1024)} MB），请下载后查看"
            )
        digest = hashlib.sha256(f"{source}:{mtime_ns}:{size}".encode()).hexdigest()
        root = self._cache_dir()
        cached = root / f"{digest}.pdf"
        if cached.is_file():
            cached.touch()
            return cached

        async with self._lock:
            if cached.is_file():
                cached.touch()
                return cached
            with tempfile.TemporaryDirectory(prefix="xsgent-lo-") as work:
                work_path = Path(work)
                profile_uri = (work_path / "profile").resolve().as_uri()
                out_dir = work_path / "out"
                out_dir.mkdir()
                cmd = [
                    self._binary,
                    f"-env:UserInstallation={profile_uri}",
                    "--headless",
                    "--norestore",
                    "--nofirststartwizard",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    str(out_dir),
                    str(source),
                ]
                # Redirect to a file so inherited pipes cannot hold wait() open.
                with (work_path / "stderr.log").open("w+b") as stderr_file:
                    spawn_kwargs: dict[str, Any] = (
                        {"start_new_session": True}
                        if os.name != "nt"
                        else hidden_window_kwargs(new_process_group=True)
                    )
                    launch = asyncio.create_task(
                        asyncio.create_subprocess_exec(
                            *cmd,
                            stdout=asyncio.subprocess.DEVNULL,
                            stderr=stderr_file,
                            **spawn_kwargs,
                        )
                    )
                    try:
                        proc = await asyncio.shield(launch)
                    except asyncio.CancelledError:
                        # Ownership begins before spawn returns: drain startup before cleanup.
                        await _drain(launch)
                        if not launch.cancelled() and launch.exception() is None:
                            await _stop_conversion(launch.result())
                        raise
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=OFFICE_PDF_TIMEOUT_SECONDS)
                    except (TimeoutError, asyncio.CancelledError) as exc:
                        await _stop_conversion(proc)
                        if isinstance(exc, TimeoutError):
                            raise PreviewError("LibreOffice 转换超时，请下载后查看") from exc
                        raise
                    # The wrapper may exit before its descendants; stop the private group
                    # before removing its profile, even after the leader has exited.
                    await _stop_conversion(proc)
                    stderr_file.seek(0)
                    stderr = stderr_file.read(4096)
                produced = sorted(out_dir.glob("*.pdf"))
                if proc.returncode != 0 or not produced:
                    detail = stderr.decode("utf-8", "replace").strip()[:300]
                    _log.warning("LibreOffice 转换失败 %s: %s", source, detail)
                    raise PreviewError(f"文档转换失败：{detail or '未知错误'}")
                temp_target = root / f".{digest}.tmp"
                try:
                    shutil.copyfile(produced[0], temp_target)
                    temp_target.replace(cached)
                finally:
                    temp_target.unlink(missing_ok=True)
            self._evict(root)
            return cached

    async def aclose(self) -> None:
        self._closing = True
        tasks = tuple(self._conversions)
        for task in tasks:
            task.cancel()
        interrupted = False
        for task in tasks:
            interrupted = await _drain(task) or interrupted
        self.close()
        if interrupted:
            raise asyncio.CancelledError

    def close(self) -> None:
        if any(not task.done() for task in self._conversions):
            raise RuntimeError("OfficePdfCache has active conversions; use aclose()")
        self._closing = True
        if self._dir is not None:
            self._dir.cleanup()
            self._dir = None


async def _drain(task: asyncio.Task[Any]) -> bool:
    """Wait for owned resources; return whether the caller was interrupted."""
    interrupted = False
    calling_task = asyncio.current_task()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # A child that has already been cancelled is an expected outcome.
            interrupted = interrupted or bool(calling_task and calling_task.cancelling())
        except Exception:
            break
    if not task.cancelled():
        task.exception()
    return interrupted


async def _stop_conversion(proc: asyncio.subprocess.Process) -> None:
    async def stop() -> None:
        await terminate_process_tree(proc)
        await proc.wait()

    task = asyncio.create_task(stop())
    interrupted = await _drain(task)
    task.result()
    if interrupted:
        raise asyncio.CancelledError
