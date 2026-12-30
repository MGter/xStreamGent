"""受管安装探测、写者 CLOEXEC 租约与只读健康模式原地转正（0046 U3，L3）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xsgent import __version__

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]


CLI_UPDATE_PROTOCOL = "rpc-v1"
WEB_AUTH_COOKIE_PREFIX = "xsgent_web"


def web_cookie_name(port: int | None) -> str:
    """Cookie 不区分端口：名字带上端口，同一主机上的多个实例互不覆盖。"""
    return f"{WEB_AUTH_COOKIE_PREFIX}_{port or 'default'}"


def web_cookie_value(token: str) -> str:
    """计算 Web 认证 Cookie 摘要值（供 WebAuth 与本地 CLI 客户端共享）。"""
    return hashlib.sha256(b"xsgent-web:" + token.encode()).hexdigest()


def managed_root_dir(override: Path | None = None) -> Path:
    """返回 0046 受管安装根目录（默认 ``$XDG_DATA_HOME/xsgent``）。"""
    if override is not None:
        return override.expanduser().resolve()
    env_root = os.environ.get("XSGENT_MANAGED_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local" / "share"
    return (base / "xsgent").resolve()


@dataclass(frozen=True)
class InstallInfo:
    """当前运行实例的安装形态与在线更新支持状态。"""

    install_mode: str  # managed | legacy | editable | windows | unknown
    update_supported: bool
    version: str
    managed_root: str
    current_dir: str
    executable: str
    channel: str
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "installMode": self.install_mode,
            "updateSupported": self.update_supported,
            "version": self.version,
            "managedRoot": self.managed_root,
            "currentDir": self.current_dir,
            "executable": self.executable,
            "channel": self.channel,
            "reason": self.reason,
        }


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _is_editable_install() -> bool:
    try:
        pkg_dir = Path(__file__).resolve().parents[2]
        return (pkg_dir.parent / "pyproject.toml").is_file() and (pkg_dir.parent / ".git").exists()
    except OSError:
        return False


def detect_install_info(
    *,
    managed_root: Path | None = None,
    executable: str | Path | None = None,
    verified_lifecycle: bool = False,
) -> InstallInfo:
    """校验 install-receipt.json、真实可执行路径与属主权限，判定是否处于受管可更新模式。"""
    root = managed_root_dir(managed_root)
    raw_exec = Path(executable) if executable is not None else Path(sys.executable)
    try:
        resolved_exec = raw_exec.resolve()
    except OSError:
        resolved_exec = raw_exec

    if sys.platform != "linux":
        return InstallInfo(
            install_mode="windows" if sys.platform == "win32" else "unknown",
            update_supported=False,
            version=__version__,
            managed_root=str(root),
            current_dir="",
            executable=str(resolved_exec),
            channel="stable",
            reason="当前平台暂仅支持手动安装更新",
        )

    current_link = root / "current"
    versions_dir = (root / "versions").resolve()
    receipt = _read_json(current_link / "install-receipt.json") if current_link.exists() else None
    updater_bin = root / "bootstrap" / "updater.py"

    if receipt is not None and receipt.get("install_mode") == "managed":
        try:
            current_real = current_link.resolve()
        except OSError:
            current_real = current_link

        exec_inside_managed = (
            current_real in raw_exec.absolute().parents
            or current_real in resolved_exec.parents
            or (current_real / ".venv").resolve() in Path(sys.prefix).resolve().parents
            or Path(sys.prefix).resolve() == (current_real / ".venv").resolve()
        )
        owner_ok = False
        if hasattr(os, "getuid"):
            with contextlib.suppress(OSError):
                owner_ok = root.stat().st_uid == os.getuid()
        exec_inside_managed = exec_inside_managed and current_real.parent == versions_dir

        if exec_inside_managed and owner_ok and updater_bin.is_file():
            keys = _read_json(root / "bootstrap/trusted_keys.json") or {}
            entries = keys.get("keys")
            active_key = any(
                isinstance(k, dict) and k.get("status") == "active"
                for k in (entries if isinstance(entries, list) else [])
            )
            supervised = bool(
                re.fullmatch(r"[0-9a-f]{32}", os.environ.get("XSGENT_UPDATE_SUPERVISOR", ""))
            )
            ready = verified_lifecycle or (
                supervised
                and active_key
                and (root / "bootstrap/supervisor.py").is_file()
                and bool(receipt.get("uv_path"))
            )
            return InstallInfo(
                install_mode="managed",
                update_supported=ready,
                version=str(receipt.get("version") or __version__),
                managed_root=str(root),
                current_dir=str(current_real),
                executable=str(resolved_exec),
                channel=str(receipt.get("channel") or "stable"),
                reason="" if ready else "需启用受管 Web 启动器及正式签名公钥；请手动安装或迁移。",
            )

        reason = (
            "受管目录属主与当前用户不一致"
            if not owner_ok
            else (
                "缺少 bootstrap/updater.py"
                if not updater_bin.is_file()
                else "当前进程未运行在受管目录版本内"
            )
        )
        return InstallInfo(
            install_mode="editable" if _is_editable_install() else "legacy",
            update_supported=False,
            version=__version__,
            managed_root=str(root),
            current_dir=str(current_real),
            executable=str(resolved_exec),
            channel=str(receipt.get("channel") or "stable"),
            reason=reason,
        )

    if _is_editable_install():
        return InstallInfo(
            install_mode="editable",
            update_supported=False,
            version=__version__,
            managed_root=str(root),
            current_dir="",
            executable=str(resolved_exec),
            channel="stable",
            reason="源码开发模式不支持在线自更新，请使用 git pull",
        )

    return InstallInfo(
        install_mode="legacy",
        update_supported=False,
        version=__version__,
        managed_root=str(root),
        current_dir="",
        executable=str(resolved_exec),
        channel="stable",
        reason="旧版安装模式不支持在线自更新，请使用 install.sh --managed 迁移",
    )


class WriterLease:
    """长驻写者进程共享锁（``flock(LOCK_SH)`` + ``FD_CLOEXEC``）。

    设计契约（0046 U3）：
    - 仅由长驻写者（Web / chat / run / scheduler）持有；只读 CLI 命令绝不获取。
    - 强制 ``os.set_inheritable(fd, False)`` 设置 ``FD_CLOEXEC``，确保 PTY 终端、工具调用
      或后台派生子进程绝不继承写者锁，避免阻塞更新器排空。
    """

    def __init__(self, *, managed_root: Path | None = None) -> None:
        self.root = managed_root_dir(managed_root)
        self.lock_path = self.root / "update" / "writer.lock"
        self._fd: int | None = None

    @property
    def active(self) -> bool:
        return self._fd is not None

    @property
    def fd(self) -> int | None:
        return self._fd

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        if _fcntl is None:
            return False
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.set_inheritable(fd, False)
        try:
            _fcntl.flock(fd, _fcntl.LOCK_SH | _fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return True

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        if _fcntl is not None:
            with contextlib.suppress(OSError):
                _fcntl.flock(fd, _fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)

    def __enter__(self) -> WriterLease:
        self.acquire()
        return self

    def __exit__(self, *_: Any) -> None:
        self.release()


@dataclass(frozen=True)
class MaintenanceState:
    """维护模式快照（来自 ``update/maintenance.json``）。"""

    active: bool
    operation_id: str = ""
    reason: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "operationId": self.operation_id,
            "reason": self.reason,
            "updatedAt": self.updated_at,
        }


def read_maintenance_state(*, managed_root: Path | None = None) -> MaintenanceState:
    root = managed_root_dir(managed_root)
    raw = _read_json(root / "update" / "maintenance.json")
    if not raw or not raw.get("active"):
        return MaintenanceState(active=False)
    return MaintenanceState(
        active=True,
        operation_id=str(raw.get("operation_id") or ""),
        reason=str(raw.get("reason") or "updating"),
        updated_at=str(raw.get("updated_at") or ""),
    )


class MaintenanceGate:
    """Web 只读健康模式与原地转正控制器（0046 U3）。

    启动时若检测到 ``maintenance.json`` 处于激活态，进程进入只读健康模式（不获取写者锁，
    仅响应 ``/api/update/health`` 与只读查询）；当更新器完成探活写入 ``committed`` 并删除
    ``maintenance.json`` 后，调用 ``check_and_promote()`` 可原地获取写者锁并转正为可写，
    无需二次重启。
    """

    def __init__(self, *, managed_root: Path | None = None) -> None:
        self.root = managed_root_dir(managed_root)
        self.lease = WriterLease(managed_root=self.root)
        self._read_only_health = read_maintenance_state(managed_root=self.root).active
        if not self._read_only_health:
            self.lease.acquire()

    @property
    def is_read_only(self) -> bool:
        if self._read_only_health:
            return True
        return read_maintenance_state(managed_root=self.root).active

    @property
    def read_only_health_mode(self) -> bool:
        return self._read_only_health

    def check_and_promote(self) -> bool:
        """检测维护标记是否已清除；若已清除且事务已稳定，原地获取写者锁并转正为可写。

        返回 ``True`` 表示当前已处于正常可写模式，``False`` 表示仍在只读维护态。
        """
        state = read_maintenance_state(managed_root=self.root)
        if state.active:
            if self.lease.active:
                self.lease.release()
            self._read_only_health = True
            return False
        if self._read_only_health:
            if not self.lease.acquire():
                return False
            self._read_only_health = False
            return True
        if not self.lease.active:
            self.lease.acquire()
        return True

    def close(self) -> None:
        self.lease.release()
