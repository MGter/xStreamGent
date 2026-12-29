"""Linux 沙箱：执行策略、bwrap / Landlock provider 与失败分类。

按设计稿 0001 的约定：

- ``danger-full-access`` 不经过 provider，直接执行原始 argv；
- 其余模式必须由 provider 包装 argv；没有可用后端时 fail-closed；
- bwrap 优先，探测失败自动降级到 Landlock；
- runner 自身失败与沙箱拒绝用不同规则区分，不能把“命令没跑起来”当成普通失败。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_landlock_exec import (
    HELPER_ERROR_PREFIX,
    HELPER_FAILURE_EXIT,
    enforcement_for_abi,
    probe_abi,
)


class SandboxUnavailable(RuntimeError):
    """没有可用沙箱后端，或沙箱无法按策略启动。"""


CapabilityStatus = Literal["verified", "partial", "unavailable", "disabled"]


@dataclass(frozen=True)
class SandboxCapabilities:
    """0036 多维沙箱能力声明（绝不把仅写限制标为全维度 full）。"""

    fs_write: CapabilityStatus = "unavailable"
    fs_read: CapabilityStatus = "unavailable"
    network: CapabilityStatus = "unavailable"
    ipc: CapabilityStatus = "unavailable"
    env_profile: CapabilityStatus = "unavailable"
    process_scope: CapabilityStatus = "unavailable"
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "fs_write": self.fs_write,
            "fs_read": self.fs_read,
            "network": self.network,
            "ipc": self.ipc,
            "env_profile": self.env_profile,
            "process_scope": self.process_scope,
            "notes": list(self.notes),
        }

    @classmethod
    def from_dict(cls, data: object) -> SandboxCapabilities | None:
        if not isinstance(data, dict):
            return None
        valid = {"verified", "partial", "unavailable", "disabled"}

        def _cap(key: str) -> CapabilityStatus:
            val = str(data.get(key, "unavailable"))
            return val if val in valid else "unavailable"  # type: ignore[return-value]

        raw_notes = data.get("notes")
        notes = tuple(str(x) for x in raw_notes) if isinstance(raw_notes, list) else ()
        return cls(
            fs_write=_cap("fs_write"),
            fs_read=_cap("fs_read"),
            network=_cap("network"),
            ipc=_cap("ipc"),
            env_profile=_cap("env_profile"),
            process_scope=_cap("process_scope"),
            notes=notes,
        )


@dataclass(frozen=True)
class SandboxExecutionPolicy:
    """一次工具调用使用的沙箱策略（0036 扩展多维隔离控制，保持旧字段向后兼容）。"""

    mode: SandboxMode
    workspace_root: Path
    additional_writable_roots: tuple[Path, ...] = ()
    granted_writable_roots: tuple[Path, ...] = ()
    env_tmp_dir: Path | None = None
    session_id: str | None = None
    network_mode: Literal["deny", "allow"] = "deny"
    strict_isolation: bool = False
    read_only_roots: tuple[Path, ...] = ()
    env_profile: str = "model_exec"


@dataclass(frozen=True)
class RunnerFailureRule:
    """识别“runner 基础设施失败、命令根本没执行”的 stderr 规则。"""

    fatal_signatures: tuple[str, ...]
    allowed_exit_codes: tuple[int, ...] | None = None
    informational_lines: tuple[str, ...] = ()

    def matches(self, returncode: int, stderr: str) -> bool:
        if returncode == 0:
            return False
        if self.allowed_exit_codes is not None and returncode not in self.allowed_exit_codes:
            return False
        ignored = {line.casefold() for line in self.informational_lines}
        lines = [
            line.strip() for line in stderr.splitlines() if line.strip().casefold() not in ignored
        ]
        text = "\n".join(lines).casefold()
        return any(signature.casefold() in text for signature in self.fatal_signatures)


@dataclass(frozen=True)
class ConfinedArgv:
    """provider 包装后的启动参数与分类规则。"""

    argv: list[str]
    enforcement: str
    denial_signatures: tuple[str, ...]
    runner_failure_rules: tuple[RunnerFailureRule, ...]


_ENFORCEMENT_LABELS = {"full": "完整强制执行", "partial": "部分强制执行"}


@dataclass(frozen=True)
class SandboxBackend:
    """用于展示的后端信息（附可选多维能力向量）。"""

    name: str
    enforcement: str
    detail: str = ""
    capabilities: SandboxCapabilities | None = field(default=None, compare=False)

    @property
    def label(self) -> str:
        """例如 ``landlock（ABI 8，完整强制执行）``；partial 显示“部分强制执行”。"""
        parts = [self.name]
        if self.detail:
            parts.append(self.detail)
        parts.append(_ENFORCEMENT_LABELS.get(self.enforcement, self.enforcement))
        return "（".join([parts[0], "，".join(parts[1:]) + "）"]) if len(parts) > 1 else parts[0]


class ConfinedFailure(StrEnum):
    """一条被包装命令非零退出的分类。"""

    RUNNER_FAILURE = "runner-failure"
    DENIED = "denied"
    COMMAND_FAILED = "command-failed"


@runtime_checkable
class SandboxProvider(Protocol):
    """把原始 argv 包装进沙箱的后端。"""

    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv: ...

    def describe(self) -> SandboxBackend | None: ...


def path_has_junction(path: Path) -> bool:
    """在 resolve 前检查原路径及其祖先，检查失败由调用方拒绝。"""
    return any(part.is_junction() for part in (path, *path.parents))


def validated_additional_writable_roots(
    policy: SandboxExecutionPolicy,
) -> tuple[Path, ...]:
    """校验额外可写根：必须存在、是目录、非符号链接；只读模式忽略它们。"""
    if policy.mode is not SandboxMode.WORKSPACE_WRITE:
        return ()
    roots: list[Path] = []
    for raw in policy.additional_writable_roots:
        root = Path(os.path.abspath(raw))
        if root.is_symlink() or path_has_junction(root):
            raise SandboxUnavailable(f"额外的可写根不能是符号链接或目录联接：{raw}")
        if not root.exists():
            raise SandboxUnavailable(f"额外的可写根不存在：{raw}")
        if not root.is_dir():
            raise SandboxUnavailable(f"额外的可写根不是目录：{raw}")
        roots.append(root)
    return tuple(roots)


def validated_granted_writable_roots(
    policy: SandboxExecutionPolicy,
) -> tuple[Path, ...]:
    """校验本次调用/角色获批的额外可写根：read-only 与 workspace-write 均生效。"""
    if policy.mode is SandboxMode.DANGER_FULL_ACCESS or not policy.granted_writable_roots:
        return ()
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in policy.granted_writable_roots:
        root = Path(os.path.abspath(raw))
        if root.is_symlink() or path_has_junction(root):
            raise SandboxUnavailable(f"授权的可写根不能是符号链接或目录联接：{raw}")
        if not root.exists():
            raise SandboxUnavailable(f"授权的可写根不存在：{raw}")
        if not root.is_dir():
            raise SandboxUnavailable(f"授权的可写根不是目录：{raw}")
        resolved = root.resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return tuple(roots)


_GENERIC_PERMISSION_SIGNATURES = frozenset({"permission denied", "权限不够", "权限被拒绝"})
_NON_SANDBOX_PERMISSION_RE = re.compile(
    r"permission denied\s*\((?:publickey|password|keyboard-interactive|gssapi|hostbased)|"
    r"permission denied,\s*please try again|"
    r"^(?:ssh|scp|sftp|rsync|curl|wget|git@[^:]+):.*permission denied|"
    r"connect to host .*permission denied|"
    r"authentication failed|"
    r"\b(?:http\s*/?\s*\d(?:\.\d)?\s+)?403\b.*permission denied|"
    r"permission denied.*\b(?:403|unauthorized|bad credentials|api[_ ]?key|token|oauth)\b",
    re.IGNORECASE,
)


def classify_failure(
    confined: ConfinedArgv,
    returncode: int,
    stderr: str,
) -> ConfinedFailure:
    """非零退出时先判 runner 失败，再判该后端的拒绝方言。

    对于通用的 ``permission denied`` 签名，按行过滤掉明显来自 SSH 认证、网络/HTTP
    等非文件系统写限制的权限错误，避免误报 ``SANDBOX_DENIED`` 误导升权提示。
    """
    if returncode == 0:
        return ConfinedFailure.COMMAND_FAILED
    if any(rule.matches(returncode, stderr) for rule in confined.runner_failure_rules):
        return ConfinedFailure.RUNNER_FAILURE
    for raw_line in stderr.splitlines() or [stderr]:
        line = raw_line.strip()
        if not line:
            continue
        folded_line = line.casefold()
        for signature in confined.denial_signatures:
            sig_folded = signature.casefold()
            if sig_folded not in folded_line:
                continue
            if sig_folded in _GENERIC_PERMISSION_SIGNATURES and _NON_SANDBOX_PERMISSION_RE.search(
                line
            ):
                continue
            return ConfinedFailure.DENIED
    return ConfinedFailure.COMMAND_FAILED


_BWRAP_RUNNER_FAILURE = RunnerFailureRule(fatal_signatures=("bwrap: ",))


def _resolve_active_toolchain_ro_roots() -> list[Path]:
    """解析当前激活解释器/虚拟环境 realpath 所在只读根（仅挂工具目录，绝不挂整个 $HOME）。"""
    home = Path.home().resolve()
    candidates = [
        Path(sys.executable).resolve().parent.parent,
        Path(sys.prefix).resolve(),
        Path(sys.base_prefix).resolve(),
    ]
    roots: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        if not cand.exists() or cand in seen:
            continue
        if cand == home or cand == Path("/"):
            continue
        seen.add(cand)
        roots.append(cand)
    return roots


class BwrapProvider:
    """bubblewrap 后端：支持兼容写隔离与 0036 严格网络/读/IPC 隔离。"""

    def __init__(self) -> None:
        self._backend = SandboxBackend(
            "bwrap",
            "full",
            capabilities=SandboxCapabilities(
                fs_write="verified",
                fs_read="partial",
                network="disabled",
                ipc="partial",
                env_profile="verified",
                process_scope="verified",
                notes=("strict_isolation_supported",),
            ),
        )

    def _confine_strict(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
        ws_root = policy.workspace_root.resolve()
        home = Path.home().resolve()
        if ws_root == home or ws_root == Path("/"):
            raise SandboxUnavailable(
                "POLICY_UNAVAILABLE：严格读隔离模式下工作区不能是宿主 HOME 或根目录"
            )
        payload = [
            "bwrap",
            "--unshare-pid",
            "--unshare-ipc",
            "--clearenv",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--die-with-parent",
        ]
        if policy.network_mode == "deny":
            payload.append("--unshare-net")

        ro_mounts: list[Path] = []
        for sys_dir in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc"):
            p_dir = Path(sys_dir)
            if p_dir.exists():
                ro_mounts.append(p_dir)
        for tc_root in _resolve_active_toolchain_ro_roots():
            if not any(tc_root == m or m in tc_root.parents for m in ro_mounts):
                ro_mounts.append(tc_root)
        for ro_extra in policy.read_only_roots:
            resolved = ro_extra.resolve()
            if resolved == home or resolved == Path("/"):
                raise SandboxUnavailable(
                    f"POLICY_UNAVAILABLE：严格读隔离拒绝挂载宽泛目录 {resolved}"
                )
            if resolved.exists() and resolved not in ro_mounts:
                ro_mounts.append(resolved)
        for m in ro_mounts:
            payload += ["--ro-bind", str(m), str(m)]

        from xsgent.agent.process_environment import build_target_env

        target_env = build_target_env(
            profile="model_exec",
            env_tmp_dir=policy.env_tmp_dir or Path("/tmp"),
            strict_home=True,
            private_home=policy.env_tmp_dir or Path("/tmp"),
            is_windows=False,
        ).env
        for k, v in sorted(target_env.items()):
            payload += ["--setenv", k, v]

        bind_roots: list[Path] = []
        if policy.mode is SandboxMode.WORKSPACE_WRITE:
            bind_roots.append(ws_root)
            bind_roots.extend(validated_additional_writable_roots(policy))
        else:
            payload += ["--ro-bind", str(ws_root), str(ws_root)]
        for granted in validated_granted_writable_roots(policy):
            if granted not in bind_roots:
                bind_roots.append(granted)
        for root in bind_roots:
            payload += ["--bind", str(root), str(root)]
        payload += ["--", *argv]
        return ConfinedArgv(
            argv=payload,
            enforcement="full",
            denial_signatures=(
                "read-only file system",
                "只读文件系统",
                "no such file or directory",
                "network is unreachable",
                "permission denied",
            ),
            runner_failure_rules=(_BWRAP_RUNNER_FAILURE,),
        )

    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
        if policy.mode is SandboxMode.DANGER_FULL_ACCESS:
            return ConfinedArgv(list(argv), "none", (), ())
        if policy.strict_isolation:
            return self._confine_strict(argv, policy)

        payload = [
            "bwrap",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--unshare-pid",
            "--proc",
            "/proc",
            "--die-with-parent",
        ]
        bind_roots: list[Path] = []
        if policy.mode is SandboxMode.WORKSPACE_WRITE:
            payload += ["--tmpfs", "/tmp"]
            bind_roots.append(policy.workspace_root.resolve())
            bind_roots.extend(validated_additional_writable_roots(policy))
        for granted in validated_granted_writable_roots(policy):
            if granted not in bind_roots:
                bind_roots.append(granted)
        for root in bind_roots:
            payload += ["--bind", str(root), str(root)]
        payload += ["--", *argv]
        return ConfinedArgv(
            argv=payload,
            enforcement="full",
            denial_signatures=("read-only file system", "只读文件系统"),
            runner_failure_rules=(_BWRAP_RUNNER_FAILURE,),
        )

    def describe(self) -> SandboxBackend | None:
        return self._backend


class LandlockProvider:
    """Landlock 后端：通过 helper 在子进程里安装写限制后 exec 命令。"""

    def __init__(self, abi: int) -> None:
        self._abi = abi
        self._enforcement = enforcement_for_abi(abi)
        self._backend = SandboxBackend(
            "landlock",
            self._enforcement,
            detail=f"ABI {abi}",
            capabilities=SandboxCapabilities(
                fs_write="verified" if self._enforcement == "full" else "partial",
                fs_read="partial",
                network="unavailable",
                ipc="unavailable",
                env_profile="verified",
                process_scope="partial",
                notes=("write_only_landlock",),
            ),
        )
        self._runner_failure = RunnerFailureRule(
            fatal_signatures=(HELPER_ERROR_PREFIX,),
            allowed_exit_codes=(HELPER_FAILURE_EXIT,),
        )

    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
        if policy.mode is SandboxMode.DANGER_FULL_ACCESS:
            return ConfinedArgv(list(argv), "none", (), ())
        if policy.strict_isolation:
            raise SandboxUnavailable(
                "POLICY_UNAVAILABLE：Landlock 当前仅强制文件写约束，"
                "无法满足严格读/网络隔离策略，拒绝降级执行"
            )

        payload = [
            sys.executable,
            "-m",
            "xsgent.agent.sandbox_landlock_exec",
            "--mode",
            policy.mode.value,
        ]
        if policy.mode is SandboxMode.WORKSPACE_WRITE:
            roots = (
                policy.workspace_root.resolve(),
                *validated_additional_writable_roots(policy),
            )
            for root in roots:
                payload += ["--writable", str(root)]
        for granted in validated_granted_writable_roots(policy):
            payload += ["--grant-writable", str(granted)]
        payload += ["--", *argv]
        return ConfinedArgv(
            argv=payload,
            enforcement=self._enforcement,
            denial_signatures=(
                "permission denied",
                "权限不够",
                "权限被拒绝",
            ),
            runner_failure_rules=(self._runner_failure,),
        )

    def describe(self) -> SandboxBackend | None:
        return self._backend


def probe_bwrap(timeout: float = 5.0) -> bool:
    """运行一次只读 profile；非零退出或出现 bwrap 错误即不可用。"""
    argv = [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--unshare-pid",
        "--proc",
        "/proc",
        "--die-with-parent",
        "--",
        "/bin/true",
    ]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if completed.returncode != 0:
        return False
    return "bwrap: " not in completed.stderr.casefold()


def probe_landlock() -> int | None:
    """返回 Landlock ABI；不可用时返回 None。"""
    return probe_abi()


_probe_ready = False
_cached_provider: SandboxProvider | None = None


def select_sandbox_provider() -> SandboxProvider | None:
    """探测并缓存后端。

    Linux 上 bwrap 优先、其次 Landlock；Windows 上返回受限令牌后端
    （``sandbox_windows``）；其他平台（macOS 等）暂无可用的 OS 沙箱实现，返回 None。
    """
    global _probe_ready, _cached_provider
    if not _probe_ready:
        if sys.platform == "linux":
            if probe_bwrap():
                _cached_provider = BwrapProvider()
            else:
                abi = probe_landlock()
                _cached_provider = LandlockProvider(abi) if abi is not None else None
        elif sys.platform == "win32":
            from xsgent.agent.sandbox_windows import select_windows_provider

            _cached_provider = select_windows_provider()
        elif sys.platform == "darwin":
            from xsgent.agent.sandbox_darwin import select_darwin_provider

            _cached_provider = select_darwin_provider()
        else:
            _cached_provider = None
        _probe_ready = True
    return _cached_provider


def reset_sandbox_probe_cache() -> None:
    """测试用：清空探测器缓存。"""
    global _probe_ready, _cached_provider
    _probe_ready = False
    _cached_provider = None
