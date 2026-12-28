"""Windows 沙箱 helper：受限令牌 + Low 完整性 + NTFS ACL + Job Object。

主进程用它包装命令 argv（``--`` 之后）。helper 自己以当前用户运行，然后：

1. 为可写根生成/复用 capability SID，给目录补上写 ACE（``SetNamedSecurityInfoW``），
   并把目录完整性标签临时设为 Low（``icacls /setintegritylevel``）；
2. 从当前进程令牌派生 ``WRITE_RESTRICTED`` 受限令牌，restricting SID 为
   [登录 SID, Everyone, 各可写根的 capability SID]，再把令牌完整性降为 Low；
3. 建 Job Object（``KILL_ON_JOB_CLOSE``），以挂起方式 ``CreateProcessAsUserW`` 启动
   目标命令，加入 Job 后恢复线程，等待并透传退出码；
4. 退出前把目录标签恢复为 Medium、删除私有临时目录；Job 关闭时残留子进程一并终止。

读权限保持调用者原有权限，写只能落在授予了 capability SID 且标为 Low 的目录里。
初始化失败时向 stderr 打印 ``xsgent-sandbox: `` 前缀并以 125 退出，由调用方识别为
runner 失败。
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import TYPE_CHECKING

from xsgent.winconsole import (
    ensure_hidden_console,
    hidden_window_kwargs,
    win_lock_file,
    win_pid_alive,
    win_unlock_file,
)

HELPER_ERROR_PREFIX = "xsgent-sandbox: "
HELPER_FAILURE_EXIT = 125

# Windows API 常量
TOKEN_ALL_ACCESS = 0xF01FF
WRITE_RESTRICTED = 0x00000008
DISABLE_MAX_PRIVILEGE = 0x00000001
LUA_TOKEN = 0x00000004
TOKEN_USER = 1
TOKEN_GROUPS = 2
TOKEN_INTEGRITY_LEVEL = 25
SE_GROUP_LOGON_ID = 0xC0000000
LOW_INTEGRITY_SID = "S-1-16-4096"
EVERYONE_SID = "S-1-1-0"

SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
GRANT_ACCESS = 1
TRUSTEE_IS_SID = 0
TRUSTEE_IS_UNKNOWN = 0
OBJECT_INHERIT_ACE = 0x1
CONTAINER_INHERIT_ACE = 0x2

FILE_GENERIC_READ = 0x00120089
FILE_GENERIC_WRITE = 0x00120116
FILE_GENERIC_EXECUTE = 0x001200A0
DELETE = 0x00010000
# 等价于 icacls 的 (M)：读写执行 + 删除，不含 WRITE_DAC / WRITE_OWNER
WRITE_MASK = FILE_GENERIC_READ | FILE_GENERIC_WRITE | FILE_GENERIC_EXECUTE | DELETE

ACL_SIZE_INFORMATION_CLASS = 2
HANDLE_FLAG_INHERIT = 0x1
STARTF_USESTDHANDLES = 0x100
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
WAIT_OBJECT_0 = 0
INFINITE = 0xFFFFFFFF
_INVALID_HANDLE = ctypes.c_void_p(-1).value

# 其他平台也可导入 provider 并构造 helper 参数。
if TYPE_CHECKING or os.name == "nt":
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]


class _TRUSTEE_W(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", wintypes.DWORD),
        ("TrusteeForm", wintypes.DWORD),
        ("TrusteeType", wintypes.DWORD),
        ("ptstrName", ctypes.c_void_p),
    ]


class _EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", wintypes.DWORD),
        ("grfAccessMode", wintypes.DWORD),
        ("grfInheritance", wintypes.DWORD),
        ("Trustee", _TRUSTEE_W),
    ]


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _setup_apis() -> None:
    """一次性声明用到的 Win32 函数原型。"""
    _advapi32.ConvertStringSidToSidW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    _advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.SetEntriesInAclW.argtypes = [
        wintypes.ULONG,
        ctypes.POINTER(_EXPLICIT_ACCESS_W),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.SetEntriesInAclW.restype = wintypes.DWORD
    _advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    _advapi32.GetAclInformation.restype = wintypes.BOOL
    _advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetAce.restype = wintypes.BOOL
    _advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _advapi32.EqualSid.restype = wintypes.BOOL
    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.CreateRestrictedToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_SID_AND_ATTRIBUTES),
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _advapi32.CreateRestrictedToken.restype = wintypes.BOOL
    _advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    _advapi32.GetLengthSid.restype = wintypes.DWORD
    _advapi32.SetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _advapi32.SetTokenInformation.restype = wintypes.BOOL
    _advapi32.CreateProcessAsUserW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    _advapi32.CreateProcessAsUserW.restype = wintypes.BOOL

    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    _kernel32.GetStdHandle.restype = wintypes.HANDLE
    _kernel32.SetHandleInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _kernel32.SetHandleInformation.restype = wintypes.BOOL
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.ResumeThread.restype = wintypes.DWORD
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL


if os.name == "nt":
    _setup_apis()


class _SetupError(RuntimeError):
    """helper 初始化失败，命令未执行。"""


class _SafeHandles:
    """记录需要关闭的 Windows 句柄，异常路径统一清理。"""

    def __init__(self) -> None:
        self._handles: list[int] = []

    def add(self, handle: int | None) -> int:
        if handle:
            self._handles.append(int(handle))
        return int(handle or 0)

    def close_all(self) -> None:
        for handle in self._handles:
            if handle:
                _kernel32.CloseHandle(handle)
        self._handles.clear()


def _win_error(message: str) -> _SetupError:
    code = ctypes.get_last_error()  # pyright: ignore[reportAttributeAccessIssue]
    return _SetupError(f"{message}（Win32 错误 {code}）")


def _valid_handle(handle: int | None) -> bool:
    return handle is not None and handle not in (0, _INVALID_HANDLE)


def _token_info_buffer(handle: int, info_class: int) -> ctypes.Array:
    """读取 TokenGroups 等变长信息，返回原始缓冲区（调用期间需保持存活）。"""
    needed = wintypes.DWORD()
    _advapi32.GetTokenInformation(handle, info_class, None, 0, ctypes.byref(needed))
    size = needed.value or 64
    buffer = ctypes.create_string_buffer(size)
    if not _advapi32.GetTokenInformation(handle, info_class, buffer, size, ctypes.byref(needed)):
        raise _win_error("读取令牌信息失败")
    return buffer


def _logon_sid(token: int) -> tuple[int, ctypes.Array]:
    """从令牌的组里找 SE_GROUP_LOGON_ID，返回 (SID 指针, 保持存活的缓冲区)。"""
    buffer = _token_info_buffer(token, TOKEN_GROUPS)
    count = ctypes.c_uint32.from_buffer(buffer, 0).value
    offset = ctypes.sizeof(ctypes.c_void_p)  # 结构体对齐：GroupCount 后填充到指针对齐
    entry_size = ctypes.sizeof(_SID_AND_ATTRIBUTES)
    for index in range(count):
        base = offset + index * entry_size
        sid_ptr = ctypes.c_void_p.from_buffer(buffer, base).value
        attrs = ctypes.c_uint32.from_buffer(buffer, base + ctypes.sizeof(ctypes.c_void_p)).value
        if attrs & SE_GROUP_LOGON_ID == SE_GROUP_LOGON_ID and sid_ptr is not None:
            return int(sid_ptr), buffer
    raise _SetupError("当前令牌里没有登录 SID")


def _local_sid(sid_str: str) -> int:
    sid_ptr = ctypes.c_void_p()
    if not _advapi32.ConvertStringSidToSidW(sid_str, ctypes.byref(sid_ptr)):
        raise _win_error(f"无法解析 SID：{sid_str}")
    return int(sid_ptr.value or 0)


def _capability_sid_for_path(path: Path) -> str:
    """按规范路径确定性派生 capability SID（S-1-4-x-y）。

    同一个工作区跨运行复用该 SID，已存在的 ACE 可跳过，避免每次遍历整棵目录树。
    """
    digest = hashlib.sha256(str(path).lower().encode("utf-8")).digest()
    x = int.from_bytes(digest[:4], "little")
    y = int.from_bytes(digest[4:8], "little")
    return f"S-1-4-{x}-{y}"


def _acl_has_write_ace(path: Path, sid_ptr: int) -> bool:
    """检查目录 DACL 里是否已有授予该 SID 完整写权限的 allow ACE。"""
    p_dacl = ctypes.c_void_p()
    p_sd = ctypes.c_void_p()
    err = _advapi32.GetNamedSecurityInfoW(
        str(path),
        SE_FILE_OBJECT,
        DACL_SECURITY_INFORMATION,
        None,
        None,
        ctypes.byref(p_dacl),
        None,
        ctypes.byref(p_sd),
    )
    if err:
        raise _SetupError(f"读取目录 ACL 失败：{path}（错误 {err}）")
    try:
        if not p_dacl.value:
            return False
        info = _ACL_SIZE_INFORMATION()
        if not _advapi32.GetAclInformation(
            p_dacl,
            ctypes.byref(info),
            ctypes.sizeof(info),
            ACL_SIZE_INFORMATION_CLASS,
        ):
            raise _win_error(f"读取 ACL 信息失败：{path}")
        for index in range(info.AceCount):
            p_ace = ctypes.c_void_p()
            if not _advapi32.GetAce(p_dacl, index, ctypes.byref(p_ace)) or not p_ace.value:
                continue
            address = int(p_ace.value)
            ace_type = ctypes.c_ubyte.from_address(address).value
            if ace_type != 0:  # ACCESS_ALLOWED_ACE_TYPE
                continue
            mask = ctypes.c_uint32.from_address(address + 4).value
            if mask & WRITE_MASK != WRITE_MASK:
                continue
            if _advapi32.EqualSid(ctypes.c_void_p(address + 8), sid_ptr):
                return True
        return False
    finally:
        if p_sd.value:
            _kernel32.LocalFree(p_sd)


def _grant_write_ace(root: Path, sid_ptr: int) -> None:
    """确保目录上有 capability SID 的可继承写 ACE（保留其他 ACE）。"""
    if not root.exists():
        raise _SetupError(f"可写根不存在：{root}")
    if root.is_symlink() or root.is_junction():
        raise _SetupError(f"可写根不能是符号链接或目录联接：{root}")
    if not root.is_dir():
        raise _SetupError(f"可写根不是目录：{root}")
    if _acl_has_write_ace(root, sid_ptr):
        return

    p_dacl = ctypes.c_void_p()
    p_sd = ctypes.c_void_p()
    err = _advapi32.GetNamedSecurityInfoW(
        str(root),
        SE_FILE_OBJECT,
        DACL_SECURITY_INFORMATION,
        None,
        None,
        ctypes.byref(p_dacl),
        None,
        ctypes.byref(p_sd),
    )
    if err:
        raise _SetupError(f"读取目录 ACL 失败：{root}（错误 {err}）")
    try:
        entry = _EXPLICIT_ACCESS_W()
        entry.grfAccessPermissions = WRITE_MASK
        entry.grfAccessMode = GRANT_ACCESS
        entry.grfInheritance = OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
        entry.Trustee.TrusteeForm = TRUSTEE_IS_SID
        entry.Trustee.TrusteeType = TRUSTEE_IS_UNKNOWN
        entry.Trustee.ptstrName = sid_ptr
        new_acl = ctypes.c_void_p()
        err = _advapi32.SetEntriesInAclW(1, ctypes.byref(entry), p_dacl, ctypes.byref(new_acl))
        if err:
            raise _SetupError(f"构造新 ACL 失败：{root}（错误 {err}）")
        try:
            err = _advapi32.SetNamedSecurityInfoW(
                str(root),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                None,
                None,
                new_acl,
                None,
            )
            if err:
                raise _SetupError(f"写入目录 ACL 失败：{root}（错误 {err}）")
        finally:
            _kernel32.LocalFree(new_acl)
    finally:
        if p_sd.value:
            _kernel32.LocalFree(p_sd)


def _icacls_path() -> str:
    system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    return os.path.join(system_root, "System32", "icacls.exe")


def _set_integrity_level(path: Path, level: str) -> None:
    """用 icacls 设置整棵目录树的可继承完整性标签（Low / Medium）。"""
    completed = subprocess.run(
        [_icacls_path(), str(path), "/setintegritylevel", f"(OI)(CI){level}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        **hidden_window_kwargs(),
    )
    if completed.returncode != 0:
        raise _SetupError(f"设置目录完整性标签 {level} 失败：{path}")


def _il_ref_dir() -> Path:
    override = os.environ.get("XSGENT_WIN_IL_REF_DIR", "").strip()
    root = Path(override) if override else Path(tempfile.gettempdir()) / "xsgent-win-il-refs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _il_key(path: Path) -> str:
    return hashlib.sha256(str(path).lower().encode("utf-8")).hexdigest()[:24]


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return win_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@contextlib.contextmanager
def _il_lock(path: Path):
    """按目录规范路径加跨进程文件锁，避免并行受限命令互相踩踏完整性标签。"""
    lock_path = _il_ref_dir() / f"{_il_key(path)}.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            if not win_lock_file(fd, exclusive=True, blocking=True):
                raise _win_error(f"获取完整性标签跨进程锁失败：{lock_path}")
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                with contextlib.suppress(OSError):
                    win_unlock_file(fd)
            else:
                import fcntl

                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _read_live_pids(
    state_path: Path, *, alive_fn: Callable[[int], bool] = _pid_is_alive
) -> list[int]:
    if not state_path.exists():
        return []
    live: list[int] = []
    with contextlib.suppress(OSError):
        for line in state_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line.isdigit():
                continue
            pid = int(line)
            if alive_fn(pid) and pid not in live:
                live.append(pid)
    return live


def _write_pids(state_path: Path, pids: list[int]) -> None:
    if not pids:
        with contextlib.suppress(OSError):
            state_path.unlink(missing_ok=True)
        return
    state_path.write_text("\n".join(str(p) for p in pids) + "\n", encoding="utf-8")


def _restore_integrity_level(path: Path) -> None:
    """退出清理：恢复 Medium；失败时不覆盖主错误。"""
    with contextlib.suppress(_SetupError, OSError):
        _set_integrity_level(path, "Medium")


def acquire_integrity_label(
    path: Path,
    *,
    pid: int | None = None,
    set_fn: Callable[[Path, str], None] = _set_integrity_level,
    alive_fn: Callable[[int], bool] = _pid_is_alive,
) -> None:
    """登记当前 helper 占用并在必要时将目录设为 Low 完整性标签。"""
    owner_pid = os.getpid() if pid is None else pid
    state_path = _il_ref_dir() / f"{_il_key(path)}.pids"
    with _il_lock(path):
        live = _read_live_pids(state_path, alive_fn=alive_fn)
        already_held = bool(live)
        if owner_pid not in live:
            live.append(owner_pid)
        if not already_held:
            set_fn(path, "Low")
        _write_pids(state_path, live)


def release_integrity_label(
    path: Path,
    *,
    pid: int | None = None,
    restore_fn: Callable[[Path], None] = _restore_integrity_level,
    alive_fn: Callable[[int], bool] = _pid_is_alive,
) -> bool:
    """释放当前 helper 占用；仅当无其他存活 helper 占用同一目录时才恢复 Medium。"""
    owner_pid = os.getpid() if pid is None else pid
    state_path = _il_ref_dir() / f"{_il_key(path)}.pids"
    with _il_lock(path):
        live = [p for p in _read_live_pids(state_path, alive_fn=alive_fn) if p != owner_pid]
        _write_pids(state_path, live)
        if not live:
            restore_fn(path)
            return True
        return False


def restore_labels(
    roots: list[Path],
    *,
    restore_fn: Callable[[Path], None] = _restore_integrity_level,
    alive_fn: Callable[[int], bool] = _pid_is_alive,
) -> None:
    """供父进程在 helper 被强杀（如超时）后恢复可写根标签（若仍有其他并行命令存活则跳过）。"""
    for root in roots:
        if not root.exists():
            continue
        state_path = _il_ref_dir() / f"{_il_key(root)}.pids"
        with _il_lock(root):
            live = _read_live_pids(state_path, alive_fn=alive_fn)
            _write_pids(state_path, live)
            if not live:
                restore_fn(root)


def _open_own_token() -> int:
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(
        _kernel32.GetCurrentProcess(), TOKEN_ALL_ACCESS, ctypes.byref(token)
    ):
        raise _win_error("打开当前进程令牌失败")
    return int(token.value or 0)


def _build_restricted_token(
    token: int,
    capability_sids: list[int],
    keepalive: list[int],
    buffers: list[ctypes.Array],
    local_sid_ptrs: list[int],
) -> int:
    """构造 WRITE_RESTRICTED 受限令牌，并把完整性级别降为 Low。"""
    # keepalive: [登录 SID, Everyone]，保证 DLL 初始化与常规读取可继续工作
    all_sids = [*keepalive, *capability_sids]
    entries = (_SID_AND_ATTRIBUTES * len(all_sids))()
    for index, sid_ptr in enumerate(all_sids):
        entries[index] = _SID_AND_ATTRIBUTES(Sid=sid_ptr, Attributes=0)

    restricted = wintypes.HANDLE()
    flags = WRITE_RESTRICTED | DISABLE_MAX_PRIVILEGE | LUA_TOKEN
    if not _advapi32.CreateRestrictedToken(
        token,
        flags,
        0,
        None,
        0,
        None,
        len(all_sids),
        entries,
        ctypes.byref(restricted),
    ):
        raise _win_error("创建受限令牌失败")
    restricted_value = int(restricted.value or 0)

    low_sid = _local_sid(LOW_INTEGRITY_SID)
    local_sid_ptrs.append(low_sid)
    sid_length = _advapi32.GetLengthSid(low_sid)
    buffer = ctypes.create_string_buffer(ctypes.sizeof(_SID_AND_ATTRIBUTES) + sid_length)
    struct = _SID_AND_ATTRIBUTES.from_buffer(buffer)
    struct.Sid = ctypes.addressof(buffer) + ctypes.sizeof(_SID_AND_ATTRIBUTES)
    struct.Attributes = 0
    ctypes.memmove(struct.Sid, low_sid, sid_length)
    buffers.append(buffer)
    if not _advapi32.SetTokenInformation(
        restricted_value,
        TOKEN_INTEGRITY_LEVEL,
        buffer,
        len(buffer),
    ):
        _kernel32.CloseHandle(restricted_value)
        raise _win_error("把令牌完整性级别降为 Low 失败")
    return restricted_value


def _make_job() -> int:
    job = _kernel32.CreateJobObjectW(None, None)
    if not _valid_handle(job):
        raise _win_error("创建 Job Object 失败")
    job_value = int(job)
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _kernel32.SetInformationJobObject(
        job_value,
        JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        _kernel32.CloseHandle(job_value)
        raise _win_error("配置 Job Object 失败")
    return job_value


def _environment_block(overrides: dict[str, str]) -> ctypes.Array:
    """构造 CreateProcess 需要的 Unicode 环境块（键不区分大小写，排序后双 NUL 结尾）。"""
    merged: dict[str, tuple[str, str]] = {}
    for key, value in os.environ.items():
        merged[key.casefold()] = (key, value)
    for key, value in overrides.items():
        merged[key.casefold()] = (key, value)
    text = "\0".join(f"{key}={value}" for key, value in merged.values()) + "\0\0"
    return ctypes.create_unicode_buffer(text)


def _build_command_line(argv: list[str]) -> str:
    """把 argv 还原成 CreateProcess 命令行。

    tools 在 Windows 上传入的是 ``[COMSPEC, "/d", "/s", "/c", command]``；
    这里必须按 cmd 的规则原样保留 command，不能交给 ``list2cmdline`` 把引号转义成
    ``\\"``。其它情况（普通可执行文件 + 参数）按标准规则转义。
    """
    if (
        len(argv) == 5
        and os.path.basename(argv[0]).casefold() in {"cmd.exe", "cmd"}
        and argv[1:4] == ["/d", "/s", "/c"]
    ):
        return f'"{argv[0]}" /d /s /c "{argv[4]}"'
    return subprocess.list2cmdline(argv)


def _child_std_handles() -> tuple[int | None, int | None, int | None]:
    """把 helper 的 std 句柄标为可继承，供子进程复用同一组管道。"""
    handles: list[int | None] = []
    for id_value in _STD_HANDLES:
        raw = _kernel32.GetStdHandle(wintypes.DWORD(id_value & 0xFFFFFFFF))
        handle = int(raw) if raw is not None else None
        if handle is not None and not _valid_handle(handle):
            handle = None
        if handle is not None:
            _kernel32.SetHandleInformation(handle, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT)
        handles.append(handle)
    return handles[0], handles[1], handles[2]


def _rmtree_with_retry(path: Path, *, attempts: int = 5, delay: float = 0.05) -> None:
    """Windows 下 Job 终止后句柄释放可能略有延迟，短暂重试避免残留私有临时目录。"""
    for attempt in range(max(1, attempts)):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt + 1 >= attempts:
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(delay)


def _validate_root(path: Path) -> Path:
    if not path.exists():
        raise _SetupError(f"可写根不存在：{path}")
    if path.is_symlink() or path.is_junction():
        raise _SetupError(f"可写根不能是符号链接或目录联接：{path}")
    if not path.is_dir():
        raise _SetupError(f"可写根不是目录：{path}")
    return path.resolve()


def _run(
    mode: str,
    workspace: Path,
    extra_roots: list[Path],
    argv: list[str],
    *,
    granted_roots: list[Path] | None = None,
) -> int:
    if not argv:
        raise _SetupError("缺少要执行的命令")

    workspace = _validate_root(workspace)
    writable_roots: list[Path] = []
    if mode == "workspace-write":
        writable_roots.append(workspace)
        for raw in extra_roots:
            writable_roots.append(_validate_root(raw))
    elif mode != "read-only":
        raise _SetupError(f"未知沙箱模式：{mode}")
    for raw in granted_roots or ():
        resolved = _validate_root(raw)
        if resolved not in writable_roots:
            writable_roots.append(resolved)

    temp_root: Path | None = None
    if mode == "workspace-write":
        temp_root = Path(tempfile.gettempdir()) / (
            f"xsgent-sbx-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        # 不用 mkdtemp：它会给目录加只有 OWNER RIGHTS 的受限 ACL，受限令牌下普通检查会失败
        temp_root.mkdir()
        for root in writable_roots:
            if temp_root.is_relative_to(root) or root.is_relative_to(temp_root):
                shutil.rmtree(temp_root, ignore_errors=True)
                raise _SetupError(f"临时目录与可写根重叠：{root}")
        writable_roots.append(temp_root)

    handles = _SafeHandles()
    local_sid_ptrs: list[int] = []  # 记录 ConvertStringSidToSid 分配，退出时释放
    label_roots: list[Path] = []
    restricted_token = 0
    job = 0
    try:
        token = handles.add(_open_own_token())
        buffers: list[ctypes.Array] = []
        logon_ptr, logon_buffer = _logon_sid(token)
        buffers.append(logon_buffer)
        everyone_ptr = _local_sid(EVERYONE_SID)
        local_sid_ptrs.append(everyone_ptr)
        keepalive = [logon_ptr, everyone_ptr]

        capability_sids: list[int] = []
        capabilities: list[tuple[Path, int]] = []
        for root in writable_roots:
            sid_str = _capability_sid_for_path(root)
            sid_ptr = _local_sid(sid_str)
            local_sid_ptrs.append(sid_ptr)
            capability_sids.append(sid_ptr)
            capabilities.append((root, sid_ptr))

        for root, sid_ptr in capabilities:
            _grant_write_ace(root, sid_ptr)
            if temp_root is not None and root == temp_root:
                # 私有临时目录仅归当前 helper 独占，退出时直接删除，不写引用计数也不做 Medium 恢复
                _set_integrity_level(root, "Low")
            else:
                acquire_integrity_label(root)
                label_roots.append(root)

        restricted_token = handles.add(
            _build_restricted_token(token, capability_sids, keepalive, buffers, local_sid_ptrs)
        )
        job = handles.add(_make_job())

        overrides: dict[str, str] = {}
        if temp_root is not None:
            overrides["TEMP"] = str(temp_root)
            overrides["TMP"] = str(temp_root)
        env_buffer = _environment_block(overrides)

        stdin_h, stdout_h, stderr_h = _child_std_handles()
        startup = _STARTUPINFOW()
        startup.cb = ctypes.sizeof(startup)
        startup.dwFlags = STARTF_USESTDHANDLES
        startup.hStdInput = stdin_h
        startup.hStdOutput = stdout_h
        startup.hStdError = stderr_h

        command_line = _build_command_line(argv)
        command_buffer = ctypes.create_unicode_buffer(command_line)
        process_info = _PROCESS_INFORMATION()
        if not _advapi32.CreateProcessAsUserW(
            restricted_token,
            None,
            command_buffer,
            None,
            None,
            True,
            CREATE_UNICODE_ENVIRONMENT | CREATE_SUSPENDED,
            ctypes.cast(env_buffer, ctypes.c_void_p),
            str(workspace),
            ctypes.byref(startup),
            ctypes.byref(process_info),
        ):
            raise _win_error(f"启动受限进程失败：{argv[0]}")

        process_handle = handles.add(int(process_info.hProcess or 0))
        thread_handle = handles.add(int(process_info.hThread or 0))
        if not _kernel32.AssignProcessToJobObject(job, process_handle):
            _kernel32.TerminateProcess(process_handle, 1)
            raise _win_error("把子进程加入 Job Object 失败")
        if _kernel32.ResumeThread(thread_handle) == 0xFFFFFFFF:
            _kernel32.TerminateProcess(process_handle, 1)
            raise _win_error("恢复子进程线程失败")

        wait_result = _kernel32.WaitForSingleObject(process_handle, INFINITE)
        if wait_result != WAIT_OBJECT_0:
            raise _win_error("等待子进程结束失败")
        exit_code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(process_handle, ctypes.byref(exit_code)):
            raise _win_error("读取子进程退出码失败")
        return int(exit_code.value)
    finally:
        # 先终止并关闭 Job Object 与句柄，确保所有孙进程退出后再恢复目录标签与清理临时目录
        if job:
            with contextlib.suppress(Exception):
                _kernel32.TerminateJobObject(job, 1)
        handles.close_all()
        for root in label_roots:
            release_integrity_label(root)
        for sid_ptr in local_sid_ptrs:
            _kernel32.LocalFree(ctypes.c_void_p(sid_ptr))
        if temp_root is not None:
            _rmtree_with_retry(temp_root)


def _parse_args(argv: list[str]) -> tuple[str, Path, list[Path], list[Path], list[str]]:
    mode: str | None = None
    workspace: Path | None = None
    extra_roots: list[Path] = []
    granted_roots: list[Path] = []
    command: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            command = argv[index + 1 :]
            break
        if arg in {"--mode", "--workspace", "--writable", "--grant-writable"}:
            if index + 1 >= len(argv):
                raise _SetupError(f"参数缺少取值：{arg}")
            value = argv[index + 1]
            if arg == "--mode":
                mode = value
            elif arg == "--workspace":
                workspace = Path(value)
            elif arg == "--writable":
                extra_roots.append(Path(value))
            else:
                granted_roots.append(Path(value))
            index += 2
            continue
        raise _SetupError(f"未知参数：{arg}")
    if mode is None or workspace is None:
        raise _SetupError("缺少 --mode 或 --workspace")
    return mode, workspace, extra_roots, granted_roots, command


_STD_HANDLES = (-10, -11, -12)  # STD_INPUT_HANDLE / STD_OUTPUT_HANDLE / STD_ERROR_HANDLE


def _ensure_hidden_console() -> None:
    """冻结后的桌面 exe 是 GUI 子系统、没有控制台；优先附加父控制台，否则分配隐藏控制台。

    受限令牌下的控制台子进程（cmd.exe、python 等）必须继承一个已存在的控制台，否则
    控制台初始化失败、子进程直接退出（退出码 5）。开发模式下 helper 由终端里的
    ``python -m`` 启动，本来就带着控制台，所以没有这个问题。
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    ensure_hidden_console()


def main(argv: list[str] | None = None) -> int:
    try:
        _ensure_hidden_console()
        mode, workspace, extra_roots, granted_roots, command = _parse_args(
            list(sys.argv[1:] if argv is None else argv)
        )
        return _run(mode, workspace, extra_roots, command, granted_roots=granted_roots)
    except _SetupError as exc:
        print(f"{HELPER_ERROR_PREFIX}{exc}", file=sys.stderr, flush=True)
        return HELPER_FAILURE_EXIT
    except Exception as exc:
        print(
            f"{HELPER_ERROR_PREFIX}{type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return HELPER_FAILURE_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
