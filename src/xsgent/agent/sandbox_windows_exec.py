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
import json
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
    win_process_create_time,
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
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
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


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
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
        ctypes.c_void_p,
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
    _kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    _kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    _kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    _kernel32.DeleteProcThreadAttributeList.restype = None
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
                raise _SetupError(f"读取原完整性 ACE 失败：{path}")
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


_LABEL_SECURITY_INFORMATION = 0x00000010
_SYSTEM_MANDATORY_LABEL_ACE_TYPE = 0x11
_SECURITY_MANDATORY_LOW_RID = 0x1000
_SECURITY_MANDATORY_MEDIUM_RID = 0x2000
_SECURITY_MANDATORY_HIGH_RID = 0x3000


def _pid_create_time(pid: int) -> int | None:
    if pid <= 0 or os.name != "nt":
        return None
    return win_process_create_time(pid)


def _holder_is_alive(
    pid: int,
    create_time: int | None,
    *,
    alive_fn: Callable[[int], bool] = _pid_is_alive,
    create_time_fn: Callable[[int], int | None] = _pid_create_time,
) -> bool:
    if not alive_fn(pid):
        return False
    if create_time is not None:
        actual = create_time_fn(pid)
        if actual is not None and actual != create_time:
            return False
    return True


def _get_integrity_level(path: Path) -> str | None:
    """通过 Win32 GetNamedSecurityInfoW 读取目录原 Mandatory Label；非 Windows 返回 None。"""
    if os.name != "nt":
        return None
    p_sacl = ctypes.c_void_p()
    p_sd = ctypes.c_void_p()
    err = _advapi32.GetNamedSecurityInfoW(
        str(path),
        SE_FILE_OBJECT,
        _LABEL_SECURITY_INFORMATION,
        None,
        None,
        None,
        ctypes.byref(p_sacl),
        ctypes.byref(p_sd),
    )
    if err:
        raise _SetupError(f"查询原完整性标签失败：{path}（错误 {err}）")
    try:
        if not p_sacl.value:
            return "Medium"
        info = _ACL_SIZE_INFORMATION()
        if not _advapi32.GetAclInformation(
            p_sacl,
            ctypes.byref(info),
            ctypes.sizeof(info),
            ACL_SIZE_INFORMATION_CLASS,
        ):
            raise _SetupError(f"读取原完整性标签失败：{path}")
        for index in range(info.AceCount):
            p_ace = ctypes.c_void_p()
            if not _advapi32.GetAce(p_sacl, index, ctypes.byref(p_ace)) or not p_ace.value:
                continue
            address = int(p_ace.value)
            ace_type = ctypes.c_ubyte.from_address(address).value
            if ace_type != _SYSTEM_MANDATORY_LABEL_ACE_TYPE:
                continue
            # Mandatory Label SID 格式为 S-1-16-<RID>，SubAuthorityCount 在 SID+1，RID 在末尾
            sid_addr = address + 8
            sub_count = ctypes.c_ubyte.from_address(sid_addr + 1).value
            if sub_count >= 1:
                rid = ctypes.c_uint32.from_address(sid_addr + 8 + (sub_count - 1) * 4).value
                if rid == _SECURITY_MANDATORY_LOW_RID:
                    return "Low"
                if rid == _SECURITY_MANDATORY_MEDIUM_RID:
                    return "Medium"
                return "Unsupported"
        # 无显式 Mandatory Label 时，Windows 有效默认级别为 Medium。
        return "Medium"
    finally:
        if p_sd.value:
            _kernel32.LocalFree(p_sd)


@contextlib.contextmanager
def _il_registry_lock():
    """全局串行化完整性标签事务表操作，防止父子目录重叠交叉持锁死锁。"""
    lock_path = _il_ref_dir() / "_registry.lock"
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


@contextlib.contextmanager
def _il_lock(path: Path):
    """兼容旧入口：委托到全局事务表锁。"""
    _ = path
    with _il_registry_lock():
        yield


def _tx_path(path: Path) -> Path:
    return _il_ref_dir() / f"{_il_key(path)}.tx.json"


def _legacy_pids_path(path: Path) -> Path:
    return _il_ref_dir() / f"{_il_key(path)}.pids"


def _write_tx_atomic(tx_path: Path, record: dict[str, object]) -> None:
    """原子落盘并 fsync 事务记录，确保设置 Low IL 前凭证已持久化。"""
    tmp_path = tx_path.with_suffix(".tmp")
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, tx_path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _read_tx_record(
    path: Path,
    *,
    alive_fn: Callable[[int], bool] = _pid_is_alive,
    create_time_fn: Callable[[int], int | None] = _pid_create_time,
) -> dict[str, object] | None:
    """读取目录的 3 态事务记录（兼容旧 .pids 文件），过滤已退出或 PID 复用的持有者。"""
    tx_file = _tx_path(path)
    if tx_file.exists():
        try:
            raw = json.loads(tx_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise _SetupError(f"完整性事务记录损坏，需恢复：{path}") from exc
        if not isinstance(raw, dict) or raw.get("state") not in {"ACTIVE", "RECOVERY_REQUIRED"}:
            raise _SetupError(f"完整性事务记录无效，需恢复：{path}")
        st = path.stat()
        identity = [st.st_dev, st.st_ino]
        if raw.get("identity") != identity:
            raise _SetupError(f"完整性事务目录身份变化，拒绝恢复：{path}")
        holders_raw = raw.get("holders", [])
        live_holders: list[dict[str, int | None]] = []
        seen: set[int] = set()
        if isinstance(holders_raw, list):
            for item in holders_raw:
                if not isinstance(item, dict):
                    continue
                pid = item.get("pid")
                ctime = item.get("create_time")
                if not isinstance(pid, int) or pid in seen:
                    continue
                ct_val = ctime if isinstance(ctime, int) else None
                if _holder_is_alive(pid, ct_val, alive_fn=alive_fn, create_time_fn=create_time_fn):
                    seen.add(pid)
                    live_holders.append({"pid": pid, "create_time": ct_val})
        return {
            "state": str(raw.get("state") or "ACTIVE"),
            "path": str(raw.get("path") or os.path.abspath(str(path))),
            "original_level": raw.get("original_level"),
            "identity": identity,
            "holders": live_holders,
        }
    legacy = _legacy_pids_path(path)
    if legacy.exists():
        raise _SetupError(f"发现旧版本完整性标签记录，原标签未知，须先恢复：{path}")
    return None


def _paths_overlap_strict(a: Path, b: Path) -> bool:
    """判断两个规范路径是否存在严格祖先/后代重叠（相同目录不算重叠）。"""
    try:
        ra = Path(os.path.normcase(os.path.abspath(str(a))))
        rb = Path(os.path.normcase(os.path.abspath(str(b))))
    except OSError:
        return False
    if ra == rb:
        return False
    return ra.is_relative_to(rb) or rb.is_relative_to(ra)


def _check_ancestor_descendant_conflict(
    path: Path,
    *,
    alive_fn: Callable[[int], bool] = _pid_is_alive,
    create_time_fn: Callable[[int], int | None] = _pid_create_time,
) -> None:
    """拒绝与当前活跃事务存在父子目录重叠的并发标签修改。"""
    del alive_fn, create_time_fn
    ref_dir = _il_ref_dir()
    for tx_file in ref_dir.glob("*.tx.json"):
        try:
            raw = json.loads(tx_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise _SetupError(f"完整性事务记录损坏：{tx_file.name}") from exc
        if not isinstance(raw, dict):
            raise _SetupError(f"完整性事务记录无效：{tx_file.name}")
        other_str = raw.get("path")
        if not isinstance(other_str, str) or not other_str:
            raise _SetupError(f"完整性事务缺少目录：{tx_file.name}")
        other_path = Path(other_str)
        if not _paths_overlap_strict(path, other_path):
            continue
        # 失效持有者也可能留下尚未恢复的标签，父子重叠一律等待恢复。
        raise _SetupError(
            f"目录 {path} 与尚未结算的事务目录 {other_path} 存在父子重叠，已拒绝并发修改完整性标签"
        )


def _restore_integrity_level(path: Path) -> None:
    """退出清理：恢复 Medium；失败时抛出由事务记录接管为 RECOVERY_REQUIRED。"""
    _set_integrity_level(path, "Medium")


def _cleanup_tx_files(path: Path) -> None:
    with contextlib.suppress(OSError):
        _tx_path(path).unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        _legacy_pids_path(path).unlink(missing_ok=True)


def acquire_integrity_label(
    path: Path,
    *,
    pid: int | None = None,
    set_fn: Callable[[Path, str], None] = _set_integrity_level,
    get_fn: Callable[[Path], str | None] = _get_integrity_level,
    alive_fn: Callable[[int], bool] = _pid_is_alive,
    create_time_fn: Callable[[int], int | None] = _pid_create_time,
) -> None:
    """登记当前 helper 占用（先持久化 ACTIVE 事务，再设置 Low IL），并拦截父子目录重叠。"""
    owner_pid = os.getpid() if pid is None else pid
    owner_ctime = create_time_fn(owner_pid)
    tx_file = _tx_path(path)
    with _il_registry_lock():
        _check_ancestor_descendant_conflict(path, alive_fn=alive_fn, create_time_fn=create_time_fn)
        record = _read_tx_record(path, alive_fn=alive_fn, create_time_fn=create_time_fn)
        if record is not None and record.get("state") == "RECOVERY_REQUIRED":
            raise _SetupError(f"目录存在待恢复完整性标签事务：{path}")
        holders: list[dict[str, int | None]] = (
            list(record["holders"])  # type: ignore[arg-type]
            if record is not None
            else []
        )
        already_held = bool(holders)
        if record is not None and not already_held:
            raise _SetupError(f"目录存在未结算完整性标签事务，须先恢复：{path}")
        original_level = (
            record["original_level"]
            if record is not None and record.get("original_level") is not None
            else get_fn(path)
        )
        if original_level not in ("Low", "Medium"):
            raise _SetupError(f"原完整性标签无法安全恢复，拒绝修改：{path}")
        st = path.stat()
        if all(h["pid"] != owner_pid for h in holders):
            holders.append({"pid": owner_pid, "create_time": owner_ctime})
        tx_record: dict[str, object] = {
            "state": "ACTIVE",
            "path": os.path.abspath(str(path)),
            "original_level": original_level,
            "identity": [st.st_dev, st.st_ino],
            "holders": holders,
        }
        # 先原子持久化 ACTIVE 事务，再执行实际标签修改，防止中途崩溃丢失凭证
        _write_tx_atomic(tx_file, tx_record)
        if not already_held and original_level != "Low":
            try:
                set_fn(path, "Low")
            except Exception:
                # set_fn 可能已部分修改磁盘；绝不删除恢复凭证。
                tx_record["holders"] = [h for h in holders if h["pid"] != owner_pid]
                tx_record["state"] = "RECOVERY_REQUIRED"
                with contextlib.suppress(OSError):
                    _write_tx_atomic(tx_file, tx_record)
                raise


def _finish_restore(
    path: Path,
    record: dict[str, object],
    *,
    restore_fn: Callable[[Path], None],
) -> bool:
    """在无存活持有者时按原标签恢复；失败则持久化 RECOVERY_REQUIRED 而不是删除凭证。"""
    original_level = record.get("original_level")
    if original_level == "Low":
        # 原目录本身就是 Low，释放占用但不擅自提权到 Medium
        _cleanup_tx_files(path)
        return False
    if original_level != "Medium":
        raise _SetupError(f"原完整性标签未知，保留事务记录：{path}")
    try:
        restore_fn(path)
    except Exception:
        failed_record: dict[str, object] = {
            "state": "RECOVERY_REQUIRED",
            "path": record.get("path", os.path.abspath(str(path))),
            "original_level": original_level,
            "identity": record.get("identity"),
            "holders": [],
        }
        with contextlib.suppress(OSError):
            _write_tx_atomic(_tx_path(path), failed_record)
        return False
    _cleanup_tx_files(path)
    return True


def release_integrity_label(
    path: Path,
    *,
    pid: int | None = None,
    restore_fn: Callable[[Path], None] = _restore_integrity_level,
    alive_fn: Callable[[int], bool] = _pid_is_alive,
    create_time_fn: Callable[[int], int | None] = _pid_create_time,
) -> bool:
    """释放当前 helper 占用；仅当存在事务记录且无其他存活持有者时恢复原标签。"""
    owner_pid = os.getpid() if pid is None else pid
    tx_file = _tx_path(path)
    with _il_registry_lock():
        record = _read_tx_record(path, alive_fn=alive_fn, create_time_fn=create_time_fn)
        if record is None:
            return False
        live = [h for h in record["holders"] if h["pid"] != owner_pid]  # type: ignore[index]
        if live:
            record["holders"] = live
            record["state"] = "ACTIVE"
            _write_tx_atomic(tx_file, record)
            return False
        return _finish_restore(path, record, restore_fn=restore_fn)


def restore_labels(
    roots: list[Path],
    *,
    restore_fn: Callable[[Path], None] = _restore_integrity_level,
    alive_fn: Callable[[int], bool] = _pid_is_alive,
    create_time_fn: Callable[[int], int | None] = _pid_create_time,
) -> None:
    """供父进程在 helper 被强杀或异常退出后恢复可写根标签。

    硬性不变量：未登记事务记录的目录绝不擅自修改其标签；仍有其他存活持有者时跳过恢复。
    """
    for root in roots:
        if not root.exists():
            continue
        with _il_registry_lock():
            record = _read_tx_record(root, alive_fn=alive_fn, create_time_fn=create_time_fn)
            if record is None:
                continue
            live = record["holders"]  # type: ignore[index]
            if live:
                record["state"] = "ACTIVE"
                _write_tx_atomic(_tx_path(root), record)
                continue
            _finish_restore(root, record, restore_fn=restore_fn)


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
    """构造 CreateProcess 需要的 Unicode 环境块（0036 S1：仅按白名单净化后输出，双 NUL 结尾）。"""
    from xsgent.agent.process_environment import build_target_env

    sanitized = build_target_env(
        profile="model_exec",
        overrides=overrides,
        is_windows=True,
    ).env
    ordered = sorted(sanitized.items(), key=lambda item: item[0].casefold())
    text = "\0".join(f"{key}={value}" for key, value in ordered) + "\0\0"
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
        if handle is not None and not _kernel32.SetHandleInformation(
            handle, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT
        ):
            raise _win_error("设置标准句柄继承属性失败")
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
    for ancestor in path.parents:
        if ancestor.is_symlink() or getattr(ancestor, "is_junction", lambda: False)():
            raise _SetupError(f"可写根的祖先目录包含符号链接或目录联接：{ancestor}")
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
    std_fallbacks = contextlib.ExitStack()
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
        # GUI/CI helper 可能没有 console stdin；为缺失流提供仅指向 NUL 的专用句柄。
        import msvcrt

        def std_or_null(handle: int | None, mode: str) -> int:
            if handle is not None:
                return handle
            stream = std_fallbacks.enter_context(open(os.devnull, mode))  # noqa: SIM115
            h = msvcrt.get_osfhandle(stream.fileno())  # pyright: ignore[reportAttributeAccessIssue]
            if not _valid_handle(h) or not _kernel32.SetHandleInformation(
                h, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT
            ):
                raise _win_error("无法准备受限子进程的 NUL 标准句柄")
            return h

        stdin_h = std_or_null(stdin_h, "rb")
        stdout_h = std_or_null(stdout_h, "wb")
        stderr_h = std_or_null(stderr_h, "wb")
        unique_std = list(dict.fromkeys(h for h in (stdin_h, stdout_h, stderr_h) if h is not None))
        startup_ex = _STARTUPINFOEXW()
        startup_ex.StartupInfo.cb = ctypes.sizeof(startup_ex)
        startup_ex.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        startup_ex.StartupInfo.hStdInput = stdin_h
        startup_ex.StartupInfo.hStdOutput = stdout_h
        startup_ex.StartupInfo.hStdError = stderr_h

        attr_buf = None
        handle_array = None
        attr_initialized = False
        creation_flags = CREATE_UNICODE_ENVIRONMENT | CREATE_SUSPENDED
        inherit_handles = bool(unique_std)
        try:
            if unique_std:
                attr_size = ctypes.c_size_t(0)
                _kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
                if attr_size.value == 0:
                    raise _win_error("查询 PROC_THREAD_ATTRIBUTE_LIST 大小失败")
                attr_buf = ctypes.create_string_buffer(attr_size.value)
                if not _kernel32.InitializeProcThreadAttributeList(
                    attr_buf, 1, 0, ctypes.byref(attr_size)
                ):
                    raise _win_error("初始化 PROC_THREAD_ATTRIBUTE_LIST 失败")
                attr_initialized = True
                handle_array = (wintypes.HANDLE * len(unique_std))(*unique_std)
                if not _kernel32.UpdateProcThreadAttribute(
                    attr_buf,
                    0,
                    PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                    handle_array,
                    ctypes.sizeof(handle_array),
                    None,
                    None,
                ):
                    raise _win_error("设置 PROC_THREAD_ATTRIBUTE_HANDLE_LIST 失败")
                startup_ex.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)
                creation_flags |= EXTENDED_STARTUPINFO_PRESENT

            command_line = _build_command_line(argv)
            command_buffer = ctypes.create_unicode_buffer(command_line)
            process_info = _PROCESS_INFORMATION()
            if not _advapi32.CreateProcessAsUserW(
                restricted_token,
                None,
                command_buffer,
                None,
                None,
                inherit_handles,
                creation_flags,
                ctypes.cast(env_buffer, ctypes.c_void_p),
                str(workspace),
                ctypes.byref(startup_ex),
                ctypes.byref(process_info),
            ):
                raise _win_error(f"启动受限进程失败：{argv[0]}")
        finally:
            if attr_initialized and attr_buf is not None:
                _kernel32.DeleteProcThreadAttributeList(attr_buf)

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
        std_fallbacks.close()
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
