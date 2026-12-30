"""L0 本机 OS 用户级持久 HMAC 密钥与 Principal 域隔离（0047-RC v2.2）。

- 唯一用途：作为本机当前 OS 用户的脱敏持久 HMAC 密钥（不碰 ~/.ssh，不落盘明文映射）。
- POSIX 仅信任 os.geteuid()，拒绝环境变量伪造；Windows 读取当前进程 Token SID。
- 文件权限/属主/类型/损坏均严格 fail-closed，绝不静默轮换覆盖既有密钥。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import stat
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from xsgent.paths import xsgent_home

ALIAS_PROTOCOL_VERSION = "xsgent-llm-alias-v2"
KEY_FILENAME = "privacy_master.key"
LOCK_FILENAME = "privacy_master.key.lock"
MARKER_FILENAME = "privacy_master.initialized"
KEY_BYTES = 32


class PrivacyIdentityError(RuntimeError):
    """本机 OS 用户密钥或安全主体校验失败（fail-closed）。"""

    def __init__(self, message: str, *, code: str = "PRIVACY_IDENTITY_ERROR") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class LocalUserPrivacyIdentity:
    """本机当前 OS 用户的持久脱敏身份（仅负责确定性短码派生，不含任何明文映射）。"""

    key: bytes = field(repr=False)
    os_principal: str
    key_generation: int = 1
    protocol_version: str = ALIAS_PROTOCOL_VERSION

    @property
    def principal_hash(self) -> str:
        return hashlib.sha256(self.os_principal.encode("utf-8")).hexdigest()[:16]


def _lp(value: str | bytes) -> bytes:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return len(raw).to_bytes(4, "big") + raw


def resolve_os_principal() -> str:
    """获取当前进程的真实 OS 安全主体（POSIX 有效 UID / Windows 进程 Token SID）。"""
    if sys.platform == "win32":
        return _resolve_windows_sid()
    if hasattr(os, "geteuid"):
        return f"posix-euid:{os.geteuid()}"
    raise PrivacyIdentityError(
        "无法获取当前操作系统安全主体。", code="PRIVACY_IDENTITY_UNSUPPORTED"
    )


def _resolve_windows_sid() -> str:
    """Windows 通过 OpenProcessToken + GetTokenInformation(TokenUser) 获取当前进程 SID。"""
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.LPWSTR),
        ]

        TOKEN_QUERY = 0x0008
        TOKEN_USER = 1

        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
        ):
            raise PrivacyIdentityError("无法打开 Windows 进程令牌。", code="PRIVACY_IDENTITY_ERROR")
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, TOKEN_USER, None, 0, ctypes.byref(needed))
            if needed.value <= 0:
                raise PrivacyIdentityError(
                    "无法查询 Windows TokenUser 长度。", code="PRIVACY_IDENTITY_ERROR"
                )
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(
                token, TOKEN_USER, buf, needed.value, ctypes.byref(needed)
            ):
                raise PrivacyIdentityError(
                    "无法读取 Windows TokenUser。", code="PRIVACY_IDENTITY_ERROR"
                )
            sid_ptr = ctypes.c_void_p.from_buffer(buf).value
            str_ptr = wintypes.LPWSTR()
            if not advapi32.ConvertSidToStringSidW(ctypes.c_void_p(sid_ptr), ctypes.byref(str_ptr)):
                raise PrivacyIdentityError("无法转换 Windows SID。", code="PRIVACY_IDENTITY_ERROR")
            try:
                sid = str_ptr.value
            finally:
                kernel32.LocalFree(str_ptr)
            if not sid:
                raise PrivacyIdentityError("Windows SID 为空。", code="PRIVACY_IDENTITY_ERROR")
            return f"win-sid:{sid}"
        finally:
            kernel32.CloseHandle(token)
    except PrivacyIdentityError:
        raise
    except Exception as exc:
        raise PrivacyIdentityError(
            f"Windows SID 解析失败：{exc}", code="PRIVACY_IDENTITY_ERROR"
        ) from None


def _validate_posix_key_fd(fd: int, expected_uid: int) -> None:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise PrivacyIdentityError("隐私密钥路径不是普通文件。", code="PRIVACY_KEY_UNSAFE")
    if st.st_uid != expected_uid:
        raise PrivacyIdentityError(
            "隐私密钥文件属主与当前有效用户不匹配。", code="PRIVACY_KEY_UNSAFE"
        )
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise PrivacyIdentityError("隐私密钥文件权限必须严格为 0600。", code="PRIVACY_KEY_UNSAFE")
    if st.st_nlink != 1:
        raise PrivacyIdentityError(
            "隐私密钥文件存在硬链接，已拒绝加载。", code="PRIVACY_KEY_UNSAFE"
        )


def _validate_posix_parent_dir(parent: Path, expected_uid: int) -> None:
    if parent.is_symlink():
        raise PrivacyIdentityError("隐私密钥父目录不得为符号链接。", code="PRIVACY_KEY_UNSAFE")
    st = os.lstat(parent)
    if not stat.S_ISDIR(st.st_mode):
        raise PrivacyIdentityError("隐私密钥父路径不是目录。", code="PRIVACY_KEY_UNSAFE")
    if st.st_uid != expected_uid:
        raise PrivacyIdentityError(
            "隐私密钥父目录属主与当前有效用户不匹配。", code="PRIVACY_KEY_UNSAFE"
        )
    if stat.S_IMODE(st.st_mode) & 0o022:
        raise PrivacyIdentityError(
            "隐私密钥父目录对其他用户可写，已拒绝。", code="PRIVACY_KEY_UNSAFE"
        )


def _parse_key_record(raw_bytes: bytes) -> tuple[bytes, int]:
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        raise PrivacyIdentityError(
            "隐私密钥文件已损坏，请人工确认后重置。", code="PRIVACY_KEY_CORRUPT"
        ) from None
    if (
        not isinstance(payload, dict)
        or payload.get("version") != 2
        or payload.get("protocol") != ALIAS_PROTOCOL_VERSION
    ):
        raise PrivacyIdentityError("隐私密钥文件版本不合法。", code="PRIVACY_KEY_CORRUPT")
    key_b64 = payload.get("key_b64")
    gen = payload.get("generation")
    if not isinstance(key_b64, str) or type(gen) is not int or gen < 1:
        raise PrivacyIdentityError("隐私密钥记录字段损坏。", code="PRIVACY_KEY_CORRUPT")
    try:
        key = base64.b64decode(key_b64.encode("ascii"), validate=True)
    except Exception:
        raise PrivacyIdentityError("隐私密钥编码损坏。", code="PRIVACY_KEY_CORRUPT") from None
    if len(key) != KEY_BYTES:
        raise PrivacyIdentityError("隐私密钥长度不合法。", code="PRIVACY_KEY_CORRUPT")
    return key, gen


def _serialize_key_record(key: bytes, generation: int) -> bytes:
    payload = {
        "version": 2,
        "protocol": ALIAS_PROTOCOL_VERSION,
        "generation": generation,
        "key_b64": base64.b64encode(key).decode("ascii"),
    }
    return (json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")


def _windows_security(fd: int) -> None:
    """Verify the actual open handle, not a path that can be swapped."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    adv = ctypes.windll.advapi32  # type: ignore[attr-defined]
    kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    sid = _resolve_windows_sid().removeprefix("win-sid:")
    sd, owner, dacl = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    adv.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    handle = msvcrt.get_osfhandle(fd)  # pyright: ignore[reportAttributeAccessIssue]
    if adv.GetSecurityInfo(
        handle, 1, 5, ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(sd)
    ):
        raise PrivacyIdentityError("无法读取密钥 ACL。", code="PRIVACY_KEY_UNSAFE")

    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    adv.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]

    def as_sid(pointer: ctypes.c_void_p) -> str:
        result = wintypes.LPWSTR()
        if not pointer or not adv.ConvertSidToStringSidW(pointer, ctypes.byref(result)):
            raise PrivacyIdentityError("无法读取 ACL SID。", code="PRIVACY_KEY_UNSAFE")
        try:
            return result.value or ""
        finally:
            kernel.LocalFree(result)

    class AclHeader(ctypes.Structure):
        _fields_ = [
            ("revision", ctypes.c_ubyte),
            ("reserved", ctypes.c_ubyte),
            ("size", wintypes.WORD),
            ("ace_count", wintypes.WORD),
            ("reserved2", wintypes.WORD),
        ]

    class AceHeader(ctypes.Structure):
        _fields_ = [
            ("kind", ctypes.c_ubyte),
            ("flags", ctypes.c_ubyte),
            ("size", wintypes.WORD),
            ("mask", wintypes.DWORD),
        ]

    try:
        control, revision = wintypes.WORD(), wintypes.DWORD()
        if (
            as_sid(owner) != sid
            or not dacl
            or not adv.GetSecurityDescriptorControl(
                sd, ctypes.byref(control), ctypes.byref(revision)
            )
            or not control.value & 0x1000
        ):  # SE_DACL_PROTECTED
            raise PrivacyIdentityError("密钥 ACL 或属主不安全。", code="PRIVACY_KEY_UNSAFE")
        count = ctypes.cast(dacl, ctypes.POINTER(AclHeader)).contents.ace_count
        granted = set()
        for n in range(count):
            ace = ctypes.c_void_p()
            if not adv.GetAce(dacl, n, ctypes.byref(ace)):
                raise PrivacyIdentityError("密钥 ACL 无法读取。", code="PRIVACY_KEY_UNSAFE")
            header = ctypes.cast(ace, ctypes.POINTER(AceHeader)).contents
            if header.kind != 0 or header.flags != 0 or header.mask != 0x1F01FF or header.size < 12:
                raise PrivacyIdentityError("密钥 ACL 权限不安全。", code="PRIVACY_KEY_UNSAFE")
            if ace.value is None:
                raise PrivacyIdentityError("密钥 ACL 内容为空。", code="PRIVACY_KEY_UNSAFE")
            granted.add(as_sid(ctypes.c_void_p(ace.value + ctypes.sizeof(AceHeader))))
        if granted != {sid, "S-1-5-18"}:
            raise PrivacyIdentityError("密钥 ACL 包含其他主体。", code="PRIVACY_KEY_UNSAFE")
    finally:
        kernel.LocalFree(sd)


def _validate_windows_path(path: Path) -> None:
    st = path.lstat()
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_nlink != 1
        or getattr(st, "st_file_attributes", 0) & 0x400
    ):
        raise PrivacyIdentityError("密钥文件类型不安全。", code="PRIVACY_KEY_UNSAFE")


def _windows_private_temp(parent: Path) -> tuple[int, Path]:
    """Create an empty file with a protected ACL atomically, before any open/read."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    adv = ctypes.windll.advapi32  # type: ignore[attr-defined]
    kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    sid = _resolve_windows_sid().removeprefix("win-sid:")
    principal = "SY" if sid == "S-1-5-18" else sid
    aces = "(A;;FA;;;SY)" + (f"(A;;FA;;;{sid})" if principal != "SY" else "")
    sd = ctypes.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"O:{principal}D:P{aces}", 1, ctypes.byref(sd), None
    ):
        raise PrivacyIdentityError("无法构造密钥 ACL。", code="PRIVACY_KEY_UNSAFE")
    path = parent / (".privacy_master_" + secrets.token_hex(16) + ".tmp")
    try:
        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), sd, False)
        handle = kernel.CreateFileW(str(path), 0xC0000000, 0, ctypes.byref(attrs), 1, 0x80, None)
        if not handle or handle == ctypes.c_void_p(-1).value:
            raise PrivacyIdentityError("无法安全创建密钥临时文件。", code="PRIVACY_KEY_UNSAFE")
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | getattr(os, "O_BINARY", 0))  # pyright: ignore[reportAttributeAccessIssue]
        except BaseException:
            kernel.CloseHandle(handle)
            path.unlink(missing_ok=True)
            raise
        return fd, path
    finally:
        kernel.LocalFree(sd)


def _atomic_write_key_file(key_path: Path, data: bytes) -> None:
    parent = key_path.parent
    if sys.platform == "win32":
        fd, tmp_path = _windows_private_temp(parent)
    else:
        fd, tmp_name = tempfile.mkstemp(prefix=".privacy_master_", suffix=".tmp", dir=str(parent))
        tmp_path = Path(tmp_name)
    try:
        if sys.platform == "win32":
            _windows_security(fd)
        else:
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, key_path)
        if sys.platform != "win32":
            dir_fd = os.open(str(parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)


def _read_private_file(path: Path) -> bytes | None:
    if sys.platform == "win32":
        try:
            _validate_windows_path(path)
        except FileNotFoundError:
            return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise PrivacyIdentityError(
            "无法安全打开隐私密钥文件。", code="PRIVACY_KEY_UNSAFE"
        ) from None
    try:
        if sys.platform == "win32":
            _windows_security(fd)
        else:
            _validate_posix_key_fd(fd, os.geteuid())
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(4097)
        if len(raw) > 4096:
            raise PrivacyIdentityError("隐私密钥文件过大。", code="PRIVACY_KEY_CORRUPT")
        return raw
    finally:
        if fd >= 0:
            os.close(fd)


def _read_existing_key(key_path: Path) -> tuple[bytes, int] | None:
    raw = _read_private_file(key_path)
    return _parse_key_record(raw) if raw is not None else None


@contextlib.contextmanager
def _identity_lock(base: Path) -> Iterator[None]:
    # Only metadata, never key bytes. Validate the lock inode on POSIX before
    # acquiring; no chmod on an existing hardlinked or foreign file.
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    lock_fd = os.open(str(base / LOCK_FILENAME), flags, 0o600)
    try:
        if sys.platform == "win32":
            from xsgent.winconsole import win_lock_file, win_unlock_file

            if not win_lock_file(lock_fd, exclusive=True, blocking=True):
                raise PrivacyIdentityError("无法获取密钥锁。", code="PRIVACY_KEY_UNSAFE")
            try:
                yield
            finally:
                win_unlock_file(lock_fd)
        else:
            import fcntl

            _validate_posix_key_fd(lock_fd, os.geteuid())
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _identity_base(home_dir: Path | None) -> Path:
    base = home_dir if home_dir is not None else xsgent_home()
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform == "win32":
        if getattr(base.lstat(), "st_file_attributes", 0) & 0x400:
            raise PrivacyIdentityError("密钥目录不得为重解析点。", code="PRIVACY_KEY_UNSAFE")
    else:
        _validate_posix_parent_dir(base, os.geteuid())
    return base


def load_or_create_local_user_identity(
    home_dir: Path | None = None,
    *,
    os_principal_override: str | None = None,
) -> LocalUserPrivacyIdentity:
    """Load identity; missing after initialization is an error, never silent rotation."""
    principal = (
        os_principal_override if os_principal_override is not None else resolve_os_principal()
    )
    base = _identity_base(home_dir)
    key_path = base / KEY_FILENAME
    marker_path = base / MARKER_FILENAME
    existing = _read_existing_key(key_path)
    if existing is not None and _read_private_file(marker_path) == b"v2\n":
        return LocalUserPrivacyIdentity(existing[0], principal, existing[1])
    with _identity_lock(base):
        existing = _read_existing_key(key_path)
        marker = _read_private_file(marker_path)
        if marker not in (None, b"v2\n"):
            raise PrivacyIdentityError("密钥初始化标记损坏。", code="PRIVACY_KEY_CORRUPT")
        if existing is not None:
            if marker is None:
                _atomic_write_key_file(marker_path, b"v2\n")
            return LocalUserPrivacyIdentity(existing[0], principal, existing[1])
        if marker is not None:
            raise PrivacyIdentityError(
                "已初始化的隐私密钥丢失，请人工恢复。", code="PRIVACY_KEY_MISSING"
            )
        _atomic_write_key_file(marker_path, b"v2\n")
        new_key = secrets.token_bytes(KEY_BYTES)
        _atomic_write_key_file(key_path, _serialize_key_record(new_key, 1))
        return LocalUserPrivacyIdentity(new_key, principal)


def rotate_local_user_identity(
    home_dir: Path | None = None,
    *,
    os_principal_override: str | None = None,
) -> LocalUserPrivacyIdentity:
    """Explicit recovery/rotation; callers must first obtain user confirmation."""
    principal = (
        os_principal_override if os_principal_override is not None else resolve_os_principal()
    )
    base = _identity_base(home_dir)
    with _identity_lock(base):
        try:
            existing = _read_existing_key(base / KEY_FILENAME)
        except PrivacyIdentityError:
            existing = None
        next_gen = existing[1] + 1 if existing is not None else 1
        _atomic_write_key_file(base / MARKER_FILENAME, b"v2\n")
        new_key = secrets.token_bytes(KEY_BYTES)
        _atomic_write_key_file(base / KEY_FILENAME, _serialize_key_record(new_key, next_gen))
        return LocalUserPrivacyIdentity(new_key, principal, next_gen)


def derive_machine_alias_code(
    identity: LocalUserPrivacyIdentity,
    category: str,
    canonical_value: str,
) -> str:
    """按 0047-RC v2.2 公式确定性派生 60-bit / 12 字符 Base32 短码。"""
    msg = (
        _lp(identity.protocol_version)
        + _lp(identity.os_principal)
        + _lp(category)
        + _lp(canonical_value)
    )
    digest = hmac.digest(identity.key, msg, "sha256")
    # 前 8 字节编码为 16 字符 Base32 后截前 12 字符（60 bit）
    return base64.b32encode(digest[:8]).decode("ascii").lower()[:12]
