"""Web 静态资源动态解析与免重启热替换（设计 0050 Phase 0）。

支持通过 ``XSGENT_WEB_STATIC_DIR`` 或受管默认覆盖目录（``~/.local/share/xsgent/static/current``）
原子切换前端静态资源（HTML/CSS/JS），无需重启 ``xsgent-web`` Python 进程。
所有覆盖目录必须通过属主、无组/其他写权限及入口文件完整性校验，失败时安全回退内置 ``static/``。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from pathlib import Path

from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from xsgent.logs import get_logger

_log = get_logger(__name__)
_REQUIRED_FILES = ("index.html", "app.css")


def default_override_static_dir() -> Path:
    """返回默认静态资源覆盖目录路径（不自动创建）。"""
    explicit = os.environ.get("XSGENT_WEB_STATIC_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(data_home).expanduser() if data_home else Path.home() / ".local" / "share"
    return base / "xsgent" / "static" / "current"


def _is_safe_dir(path: Path) -> bool:
    """校验覆盖目录安全属性：真实目录、当前用户拥有（POSIX）且无组/其他写权限。"""
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if os.name == "posix" and hasattr(os, "getuid"):
        if info.st_uid != os.getuid():
            return False
        if info.st_mode & 0o022:
            return False
    for name in _REQUIRED_FILES:
        entry = resolved / name
        try:
            entry_resolved = entry.resolve(strict=True)
            entry_info = entry_resolved.stat()
        except OSError:
            return False
        if not entry_resolved.is_relative_to(resolved) or not stat.S_ISREG(entry_info.st_mode):
            return False
    return True


def resolve_static_dir(
    builtin_dir: Path,
    *,
    override_dir: Path | None = None,
) -> tuple[Path, str]:
    """返回 ``(实际静态根目录, "override" | "builtin")``；校验失败时回退内置目录。"""
    candidate = override_dir if override_dir is not None else default_override_static_dir()
    if candidate.exists() or candidate.is_symlink():
        if _is_safe_dir(candidate):
            return candidate.resolve(), "override"
        _log.warning("静态资源覆盖目录未通过安全或完整性校验，已回退内置目录：%s", candidate)
    return builtin_dir.resolve(), "builtin"


def _read_manifest_revision(root: Path) -> str:
    manifest = root / "asset-manifest.json"
    try:
        if not manifest.is_file():
            return ""
        resolved = manifest.resolve(strict=True)
        if not resolved.is_relative_to(root):
            return ""
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    rev = data.get("revision") if isinstance(data, dict) else None
    if isinstance(rev, str) and rev.strip():
        return rev.strip()[:64]
    return ""


def compute_static_revision(root: Path) -> str:
    """计算静态资源目录的轻量修订标识（优先读取 asset-manifest.json）。"""
    manifest_rev = _read_manifest_revision(root)
    if manifest_rev:
        return manifest_rev
    digest = hashlib.sha256()
    candidates: list[Path] = []
    for name in _REQUIRED_FILES:
        p = root / name
        if p.is_file():
            candidates.append(p)
    js_dir = root / "js"
    if js_dir.is_dir():
        candidates.extend(sorted(p for p in js_dir.glob("*.js") if p.is_file()))
    for item in candidates:
        try:
            st = item.stat()
            rel = item.relative_to(root).as_posix()
            digest.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode())
        except OSError:
            continue
    return digest.hexdigest()[:12]


class DynamicStaticFiles:
    """按请求动态解析静态资源目录的 ASGI 包装器，支持原子切换软链免重启生效。"""

    def __init__(
        self,
        default_dir: Path,
        *,
        override_dir: Path | None = None,
    ) -> None:
        self._default_dir = default_dir.resolve()
        self._override_dir = override_dir
        self._lock = threading.Lock()
        self._cached_root: Path | None = None
        self._cached_source: str = "builtin"
        self._cached_rev: str = ""
        self._cached_app: ASGIApp | None = None

    def current_info(self) -> tuple[Path, str, str]:
        """返回 ``(root, source, revision)`` 并按需刷新缓存。"""
        root, source = resolve_static_dir(self._default_dir, override_dir=self._override_dir)
        rev = compute_static_revision(root)
        with self._lock:
            if self._cached_root != root or self._cached_app is None:
                self._cached_root = root
                self._cached_source = source
                self._cached_rev = rev
                self._cached_app = StaticFiles(directory=root)
            else:
                self._cached_source = source
                self._cached_rev = rev
            return root, source, rev

    def _app_and_rev(self) -> tuple[ASGIApp, str]:
        root, source = resolve_static_dir(self._default_dir, override_dir=self._override_dir)
        rev = compute_static_revision(root)
        with self._lock:
            if self._cached_root != root or self._cached_app is None:
                self._cached_root = root
                self._cached_source = source
                self._cached_rev = rev
                self._cached_app = StaticFiles(directory=root)
            else:
                self._cached_source = source
                self._cached_rev = rev
            return self._cached_app, rev

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            app, _ = self._app_and_rev()
            await app(scope, receive, send)
            return
        app, rev = self._app_and_rev()

        async def send_with_rev(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                headers.append((b"x-xsgent-assets-rev", rev.encode("ascii", errors="ignore")))
                message["headers"] = headers
            await send(message)

        await app(scope, receive, send_with_rev)
