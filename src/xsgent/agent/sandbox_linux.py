"""Linux 沙箱：执行策略、bwrap / Landlock provider 与失败分类。

按设计稿 0001 的约定：

- ``danger-full-access`` 不经过 provider，直接执行原始 argv；
- 其余模式必须由 provider 包装 argv；没有可用后端时 fail-closed；
- bwrap 优先，探测失败自动降级到 Landlock；
- runner 自身失败与沙箱拒绝用不同规则区分，不能把“命令没跑起来”当成普通失败。
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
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


CapabilityStatus = Literal["verified", "partial", "unavailable", "disabled", "unverified"]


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
        valid = {"verified", "partial", "unavailable", "disabled", "unverified"}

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


_SENSITIVE_HOME_RELPATHS: tuple[tuple[str, ...], ...] = (
    (".ssh",),
    (".aws",),
    (".gnupg",),
    (".kube",),
    (".docker",),
    (".config", "gh"),
    (".git-credentials",),
    (".netrc",),
)


def _path_has_symlink_component(path: Path) -> bool:
    """检查路径本身及全部祖先目录是否包含符号链接（防路径别名穿越）。"""
    return any(part.is_symlink() for part in (path, *path.parents))


def resolve_xsgent_home(
    env: Mapping[str, str] | None = None,
    *,
    home_dir: Path | None = None,
) -> Path:
    """解析实际 XSGENT_HOME 的规范路径（优先环境变量 XSGENT_HOME，否则 ~/.xsgent）。"""
    source = os.environ if env is None else env
    raw = str(source.get("XSGENT_HOME") or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
    else:
        base = home_dir if home_dir is not None else Path.home()
        candidate = base / ".xsgent"
    return Path(os.path.realpath(os.path.abspath(candidate)))


def _sensitive_roots(
    *,
    home_dir: Path | None = None,
    xsgent_home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path, tuple[Path, ...]]:
    home_resolved = Path(
        os.path.realpath(os.path.abspath(home_dir if home_dir is not None else Path.home()))
    )
    xsg_resolved = (
        Path(os.path.realpath(os.path.abspath(xsgent_home)))
        if xsgent_home is not None
        else resolve_xsgent_home(env, home_dir=home_resolved)
    )
    sensitive = [xsg_resolved]
    for rel in _SENSITIVE_HOME_RELPATHS:
        sensitive.append(Path(os.path.realpath(os.path.abspath(home_resolved.joinpath(*rel)))))
    return home_resolved, xsg_resolved, tuple(sensitive)


def is_sensitive_or_broad_mount_root(
    resolved: Path,
    *,
    home_dir: Path | None = None,
    xsgent_home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """判定规范化后的目录是否命中根目录、HOME 及祖先、XSGENT_HOME 或敏感凭据目录。"""
    home_resolved, xsg_resolved, sensitive_list = _sensitive_roots(
        home_dir=home_dir, xsgent_home=xsgent_home, env=env
    )
    if resolved == Path(resolved.anchor):
        return f"根目录 {resolved}"
    if resolved == home_resolved or resolved in home_resolved.parents:
        return f"宿主 HOME 或其祖先目录 {resolved}"
    if (
        resolved == xsg_resolved
        or xsg_resolved in resolved.parents
        or resolved in xsg_resolved.parents
    ):
        return f"XSGENT_HOME 或其包含/子目录 {resolved}"
    for sens in sensitive_list:
        if resolved == sens or sens in resolved.parents or resolved in sens.parents:
            return f"敏感凭据目录 {resolved}"
    return None


def validate_strict_mount_root(
    raw: Path,
    *,
    label: str = "挂载根",
    home_dir: Path | None = None,
    xsgent_home: Path | None = None,
    env: Mapping[str, str] | None = None,
    reject_ancestor_symlinks: bool = False,
) -> Path:
    """统一校验严格沙箱挂载根：拒绝符号链接/联接、HOME 祖先、实际 XSGENT_HOME 与敏感目录。"""
    abs_path = Path(os.path.abspath(raw))
    if abs_path.is_symlink() or path_has_junction(abs_path):
        raise SandboxUnavailable(f"POLICY_UNAVAILABLE：{label}不能是符号链接或目录联接：{raw}")
    if reject_ancestor_symlinks and _path_has_symlink_component(abs_path):
        raise SandboxUnavailable(f"POLICY_UNAVAILABLE：{label}祖先包含符号链接别名：{raw}")
    resolved = Path(os.path.realpath(abs_path))
    reason = is_sensitive_or_broad_mount_root(
        resolved, home_dir=home_dir, xsgent_home=xsgent_home, env=env
    )
    if reason is not None:
        raise SandboxUnavailable(f"POLICY_UNAVAILABLE：严格模式拒绝将{label}指向{reason}")
    return resolved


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
        if policy.strict_isolation:
            root = validate_strict_mount_root(root, label="额外可写根")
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
        resolved = (
            validate_strict_mount_root(root, label="授权可写根")
            if policy.strict_isolation
            else root.resolve()
        )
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
    # 保留词法路径和真实路径：uv 的 venv Python 可能经过多级链接/目录别名。
    # 仅挂最终 realpath 会令 sandbox 内仍指向旧别名的解释器无法启动。
    executable = Path(os.path.abspath(sys.executable))
    candidates = [Path(sys.prefix), Path(sys.base_prefix), executable.resolve().parent.parent]
    visited: set[Path] = set()
    current = executable
    while current not in visited:
        visited.add(current)
        candidates.append(current.parent.parent)
        if not current.is_symlink():
            break
        current = Path(os.path.abspath(current.parent / os.readlink(current)))
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in candidates:
        cand = Path(os.path.abspath(raw))
        if not cand.exists() or cand in seen:
            continue
        if (
            is_sensitive_or_broad_mount_root(cand, home_dir=home) is not None
            or is_sensitive_or_broad_mount_root(cand.resolve(), home_dir=home) is not None
        ):
            continue
        seen.add(cand)
        roots.append(cand)
    return roots


def require_strict_capabilities(
    policy: SandboxExecutionPolicy, backend: SandboxBackend | None
) -> None:
    """严格请求必须验证各必需维度，不从 legacy enforcement 或 notes 推导能力。"""
    if not policy.strict_isolation:
        return
    if policy.mode is SandboxMode.DANGER_FULL_ACCESS:
        raise SandboxUnavailable("POLICY_UNAVAILABLE：严格隔离不能跳过沙箱")
    caps = backend.capabilities if backend is not None else None
    required = ["fs_write", "fs_read", "ipc", "env_profile", "process_scope"]
    if policy.network_mode == "deny":
        required.append("network")
    missing = [name for name in required if caps is None or getattr(caps, name) != "verified"]
    if missing:
        raise SandboxUnavailable("POLICY_UNAVAILABLE：严格隔离能力未验证：" + ", ".join(missing))


_TRUSTED_BWRAP = "/usr/bin/bwrap"


class BwrapProvider:
    """bubblewrap 后端：支持兼容写隔离与 0036 严格网络/读/IPC 隔离。"""

    def __init__(self, *, capabilities: SandboxCapabilities | None = None) -> None:
        # 未经当前宿主机运行时探测验证的能力绝不静态标为 verified
        caps = (
            capabilities
            if capabilities is not None
            else SandboxCapabilities(
                fs_write="unverified",
                fs_read="unverified",
                network="unverified",
                ipc="unverified",
                env_profile="verified",
                process_scope="unverified",
                notes=("strict_isolation_supported", "unprobed_capabilities"),
            )
        )
        self._backend = SandboxBackend("bwrap", "full", capabilities=caps)
        self._probed = capabilities is not None

    def _confine_strict(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
        ws_root = validate_strict_mount_root(policy.workspace_root, label="工作区")
        if policy.env_tmp_dir is not None:
            tmp = validate_strict_mount_root(policy.env_tmp_dir, label="私有临时目录")
            if tmp not in validated_granted_writable_roots(policy) and not (
                policy.mode is SandboxMode.WORKSPACE_WRITE and tmp.is_relative_to(ws_root)
            ):
                raise SandboxUnavailable("POLICY_UNAVAILABLE：私有临时目录未获写授权")
        payload = [
            _TRUSTED_BWRAP,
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
        # /etc 不整体暴露；仅映射常规运行/解析所需的非秘密配置。
        for sys_dir in (
            "/usr",
            "/bin",
            "/sbin",
            "/lib",
            "/lib64",
            "/etc/ssl/certs",
            "/etc/alternatives",
            "/etc/hosts",
            "/etc/resolv.conf",
            "/etc/nsswitch.conf",
            "/etc/ld.so.cache",
            "/etc/passwd",
            "/etc/group",
            "/etc/localtime",
        ):
            p_dir = Path(sys_dir)
            if p_dir.exists():
                reason = is_sensitive_or_broad_mount_root(p_dir.resolve())
                if reason is not None:
                    raise SandboxUnavailable(
                        f"POLICY_UNAVAILABLE：系统挂载与保护目录重叠：{reason}"
                    )
                ro_mounts.append(p_dir)
        for tc_root in _resolve_active_toolchain_ro_roots():
            if not any(tc_root == m or m in tc_root.parents for m in ro_mounts):
                ro_mounts.append(tc_root)
        for ro_extra in policy.read_only_roots:
            resolved = validate_strict_mount_root(ro_extra, label="额外只读根")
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
            if policy.strict_isolation:
                raise SandboxUnavailable("POLICY_UNAVAILABLE：严格隔离不能跳过沙箱")
            return ConfinedArgv(list(argv), "none", (), ())
        if policy.strict_isolation:
            require_strict_capabilities(policy, self._backend)
            return self._confine_strict(argv, policy)

        payload = [
            _TRUSTED_BWRAP if self._probed else "bwrap",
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
            if policy.strict_isolation:
                raise SandboxUnavailable("POLICY_UNAVAILABLE：严格隔离不能跳过沙箱")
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
        _TRUSTED_BWRAP,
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
    from xsgent.agent.process_environment import build_launcher_env

    try:
        completed = subprocess.run(
            argv,
            env=build_launcher_env(),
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


def _probe_bwrap_flags(extra_flags: tuple[str, ...], *, timeout: float = 5.0) -> bool:
    argv = [
        _TRUSTED_BWRAP,
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        *extra_flags,
        "--die-with-parent",
        "--",
        "/bin/true",
    ]
    from xsgent.agent.process_environment import build_launcher_env

    try:
        completed = subprocess.run(
            argv,
            env=build_launcher_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0 and "bwrap: " not in completed.stderr.casefold()


def probe_bwrap_capabilities(
    timeout: float = 5.0, *, diagnostic: Callable[[str], None] | None = None
) -> SandboxCapabilities:
    """验证实际严格 profile，而非把参数探活当作隔离事实。仅使用合成文件和本地连接。"""
    if not probe_bwrap():
        return SandboxCapabilities(notes=("bwrap_probe_failed",))
    # 旧写隔离仍可使用；严格能力没有全部证明时一律拒绝。
    unavailable = SandboxCapabilities(fs_write="partial", notes=("strict_profile_unavailable",))
    if not _probe_bwrap_flags(
        ("--unshare-net", "--unshare-ipc", "--unshare-pid", "--proc", "/proc"), timeout=timeout
    ):
        return unavailable
    from dataclasses import replace

    from xsgent.agent.process_environment import build_launcher_env

    def failure(stage: str, detail: str = "") -> SandboxCapabilities:
        if diagnostic is not None:
            diagnostic(f"{stage}: {detail}")
        return replace(unavailable, notes=(*unavailable.notes, stage))

    try:
        with tempfile.TemporaryDirectory(prefix="xsgent-cap-") as raw:
            base = Path(raw)
            workspace = base / "workspace"
            workspace.mkdir()
            outside = base / "outside"
            outside.write_text("synthetic", encoding="utf-8")
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                port = listener.getsockname()[1]
                namespaces = {k: os.readlink(f"/proc/self/ns/{k}") for k in ("net", "ipc", "pid")}
                script = """
import json, os, socket, subprocess, sys
from pathlib import Path
ws, outside, port = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
ok = {}
(ws/'write').write_text('fixture')
ok['write'] = (ws/'write').read_text() == 'fixture'
ok['read'] = not outside.exists()
ok['env'] = os.environ.get('XSGENT_PROBE_CANARY') is None
for kind in ('net', 'ipc', 'pid'):
    ok[kind] = os.readlink('/proc/self/ns/' + kind)
try:
    with socket.create_connection(('127.0.0.1', port), timeout=0.5):
        ok['network_denied'] = False
except OSError:
    ok['network_denied'] = True
# 后台子进程在沙箱退出后不应继续改写工作区。
subprocess.Popen([sys.executable, '-c',
    "import time; from pathlib import Path; time.sleep(0.6); "
    "Path('orphan-probe').write_text('fixture')"],
    cwd=ws, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(json.dumps(ok))
"""
                provider = BwrapProvider()
                policy = SandboxExecutionPolicy(
                    SandboxMode.WORKSPACE_WRITE, workspace, strict_isolation=True
                )
                confined = provider._confine_strict(
                    [sys.executable, "-c", script, str(workspace), str(outside), str(port)], policy
                )
                env = build_launcher_env()
                env["XSGENT_PROBE_CANARY"] = "synthetic"
                proc = subprocess.run(
                    confined.argv,
                    cwd=workspace,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
                if proc.returncode != 0:
                    return failure(f"strict_rw_exit_{proc.returncode}", proc.stderr.strip()[:240])
                fact = json.loads(proc.stdout)
                time.sleep(0.8)
                if (workspace / "orphan-probe").exists():
                    return failure("process_scope_probe_failed")
                readonly = SandboxExecutionPolicy(
                    SandboxMode.READ_ONLY, workspace, strict_isolation=True
                )
                denied = provider._confine_strict(
                    [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; Path('read-only-probe').write_text('fixture')",
                    ],
                    readonly,
                )
                ro = subprocess.run(
                    denied.argv,
                    cwd=workspace,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
                if not (
                    ro.returncode != 0
                    and not (workspace / "read-only-probe").exists()
                    and "bwrap:" not in ro.stderr.casefold()
                ):
                    return failure(
                        f"read_only_probe_failed_{ro.returncode}", ro.stderr.strip()[:160]
                    )
                if not (
                    fact.get("write")
                    and fact.get("read")
                    and fact.get("env")
                    and fact.get("network_denied")
                    and all(fact.get(k) != namespaces[k] for k in namespaces)
                ):
                    return failure(
                        "strict_fact_mismatch:"
                        + str({k: fact.get(k) for k in ("write", "read", "env", "network_denied")})
                        + "; namespaces="
                        + str([k for k in namespaces if fact.get(k) == namespaces[k]])
                    )
                return SandboxCapabilities(
                    fs_write="verified",
                    fs_read="verified",
                    network="verified",
                    ipc="verified",
                    env_profile="verified",
                    process_scope="verified",
                    notes=("strict_profile_probed",),
                )
    except (OSError, ValueError, subprocess.TimeoutExpired, SandboxUnavailable) as exc:
        return failure(type(exc).__name__, str(exc)[:240])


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
                _cached_provider = BwrapProvider(capabilities=probe_bwrap_capabilities())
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
