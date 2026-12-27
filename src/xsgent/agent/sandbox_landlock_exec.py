"""Landlock 沙箱启动器：在被限制的进程里安装规则，然后 exec 原命令。

这个模块既会被 ``sandbox_linux`` 导入（用于探测 ABI），也会由 provider 通过
``python -m xsgent.agent.sandbox_landlock_exec`` 作为子进程启动。启动器只限制
写类文件访问：读取范围不收紧，网络也不隔离。

若启动器自身失败，会向 stderr 输出以 ``xsgent-sandbox: `` 开头的行并以 125 退出；
这样上层能把“沙箱没启动起来”和“命令被沙箱拒绝”区分开。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import sys
from dataclasses import dataclass
from typing import Any, NoReturn

HELPER_ERROR_PREFIX = "xsgent-sandbox: "
HELPER_FAILURE_EXIT = 125

# Linux 通用 syscall 编号
_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_CREATE_RULESET_VERSION = 1
_LANDLOCK_RULE_PATH_BENEATH = 1
_PR_SET_NO_NEW_PRIVS = 38

# Landlock 文件写类权限（ABI 1 起）
FS_WRITE_FILE = 1 << 1
FS_REMOVE_DIR = 1 << 4
FS_REMOVE_FILE = 1 << 5
FS_MAKE_CHAR = 1 << 6
FS_MAKE_DIR = 1 << 7
FS_MAKE_REG = 1 << 8
FS_MAKE_SOCK = 1 << 9
FS_MAKE_FIFO = 1 << 10
FS_MAKE_BLOCK = 1 << 11
FS_MAKE_SYM = 1 << 12
# ABI 2 起
FS_REFER = 1 << 13
# ABI 3 起
FS_TRUNCATE = 1 << 14

_BASE_WRITE_RIGHTS = (
    FS_WRITE_FILE
    | FS_REMOVE_DIR
    | FS_REMOVE_FILE
    | FS_MAKE_CHAR
    | FS_MAKE_DIR
    | FS_MAKE_REG
    | FS_MAKE_SOCK
    | FS_MAKE_FIFO
    | FS_MAKE_BLOCK
    | FS_MAKE_SYM
)

# 只读模式下仍允许写入的必要设备 sink
_READ_ONLY_SINKS = ("/dev/null", "/dev/zero", "/dev/full", "/dev/tty")
# 工作区可写模式下额外的全局可写目录
_WORKSPACE_WRITABLE_DIRS = ("/tmp",)


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    ]


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def probe_abi() -> int | None:
    """返回内核支持的 Landlock ABI 版本；不可用时返回 None。"""
    if sys.platform != "linux":
        return None
    try:
        libc = _libc()
        result = libc.syscall(
            ctypes.c_long(_SYS_LANDLOCK_CREATE_RULESET),
            ctypes.c_void_p(0),
            ctypes.c_size_t(0),
            ctypes.c_uint(_LANDLOCK_CREATE_RULESET_VERSION),
        )
    except (OSError, AttributeError):
        return None
    return int(result) if result >= 1 else None


def handled_rights_for_abi(abi: int) -> int:
    """按 ABI 版本选择能够处理的写类权限。"""
    rights = _BASE_WRITE_RIGHTS
    if abi >= 2:
        rights |= FS_REFER
    if abi >= 3:
        rights |= FS_TRUNCATE
    return rights


def enforcement_for_abi(abi: int) -> str:
    """缺少 REFER/TRUNCATE 的旧 ABI 只能部分强制执行。"""
    return "full" if abi >= 3 else "partial"


def _syscall(number: int, *args: Any) -> int:
    libc = _libc()
    result = libc.syscall(ctypes.c_long(number), *args)
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return int(result)


@dataclass(frozen=True)
class _Rule:
    path: str
    allowed_access: int
    is_directory: bool


def _validate_directory(path: str) -> None:
    """额外的可写根必须是真实存在的目录，且不能是符号链接。"""
    if os.path.islink(path):
        raise ValueError(f"额外的可写根不能是符号链接：{path}")
    if not os.path.exists(path):
        raise ValueError(f"额外的可写根不存在：{path}")
    if not os.path.isdir(path):
        raise ValueError(f"额外的可写根不是目录：{path}")


def _build_rules(
    mode: str,
    writable_roots: list[str],
    handled: int,
    *,
    granted_roots: list[str] | None = None,
) -> list[_Rule]:
    """生成 PATH_BENEATH 规则：写类权限只授予允许的根。"""
    file_rights = FS_WRITE_FILE
    if handled & FS_TRUNCATE:
        file_rights |= FS_TRUNCATE

    rules = [_Rule(path, file_rights, False) for path in _READ_ONLY_SINKS if os.path.exists(path)]

    if mode == "workspace-write":
        for path in _WORKSPACE_WRITABLE_DIRS:
            if os.path.isdir(path):
                rules.append(_Rule(path, handled, True))
        for root in writable_roots:
            _validate_directory(root)
            rules.append(_Rule(root, handled, True))
    elif mode == "read-only":
        # 只读模式不接受 additional_writable_roots（--writable）
        pass
    else:
        raise ValueError(f"不支持的沙箱模式：{mode}")

    for root in granted_roots or ():
        _validate_directory(root)
        rules.append(_Rule(root, handled, True))
    return rules


def _install_rules(handled: int, rules: list[_Rule]) -> None:
    """创建规则集、添加路径规则并限制当前进程。"""
    attr = _RulesetAttr(handled_access_fs=handled)
    ruleset_fd = _syscall(
        _SYS_LANDLOCK_CREATE_RULESET,
        ctypes.byref(attr),
        ctypes.c_size_t(ctypes.sizeof(attr)),
        ctypes.c_uint(0),
    )
    try:
        for rule in rules:
            try:
                # O_PATH / O_CLOEXEC 仅 Linux 定义；类型存根在非 Linux 平台可能缺失
                parent_fd = os.open(  # pyright: ignore[reportAttributeAccessIssue]
                    rule.path,
                    os.O_PATH | os.O_CLOEXEC,  # pyright: ignore[reportAttributeAccessIssue]
                )
            except OSError as exc:
                raise OSError(exc.errno, f"无法打开可写根 {rule.path}：{exc.strerror}") from exc
            try:
                path_attr = _PathBeneathAttr(
                    allowed_access=rule.allowed_access,
                    parent_fd=parent_fd,
                )
                _syscall(
                    _SYS_LANDLOCK_ADD_RULE,
                    ctypes.c_int(ruleset_fd),
                    ctypes.c_int(_LANDLOCK_RULE_PATH_BENEATH),
                    ctypes.byref(path_attr),
                    ctypes.c_uint(0),
                )
            finally:
                os.close(parent_fd)

        libc = _libc()
        libc.prctl.restype = ctypes.c_int
        result = libc.prctl(
            ctypes.c_int(_PR_SET_NO_NEW_PRIVS),
            ctypes.c_ulong(1),
            ctypes.c_ulong(0),
            ctypes.c_ulong(0),
            ctypes.c_ulong(0),
        )
        if result != 0:
            err = ctypes.get_errno()
            raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) 失败：{os.strerror(err)}")
        _syscall(
            _SYS_LANDLOCK_RESTRICT_SELF,
            ctypes.c_int(ruleset_fd),
            ctypes.c_uint(0),
        )
    finally:
        os.close(ruleset_fd)


def _fail(message: str) -> NoReturn:
    print(f"{HELPER_ERROR_PREFIX}{message}", file=sys.stderr, flush=True)
    raise SystemExit(HELPER_FAILURE_EXIT)


def main(argv: list[str] | None = None) -> None:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" not in raw:
        _fail("缺少 -- 分隔符，无法确定要执行的命令")
    split = raw.index("--")
    options, command = raw[:split], raw[split + 1 :]
    if not command:
        _fail("没有要执行的命令")

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--writable", action="append", default=[])
    parser.add_argument("--grant-writable", action="append", default=[])
    try:
        parsed = parser.parse_args(options)
    except SystemExit as exc:
        _fail(f"参数不合法：{exc}")

    abi = probe_abi()
    if abi is None:
        _fail("Landlock 不可用（内核不支持或被禁用）")
    handled = handled_rights_for_abi(abi)
    if not handled & FS_WRITE_FILE:
        _fail("Landlock 无法限制常规文件写入")

    try:
        rules = _build_rules(
            parsed.mode, parsed.writable, handled, granted_roots=parsed.grant_writable
        )
        _install_rules(handled, rules)
    except (OSError, ValueError) as exc:
        _fail(str(exc))

    try:
        os.execvp(command[0], command)
    except OSError as exc:
        _fail(f"无法执行命令 {command[0]}：{exc}")


if __name__ == "__main__":
    main()
