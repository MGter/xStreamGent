"""macOS 实验性 Seatbelt 沙箱后端（0036 S3：默认 fail-closed，显式 opt-in）。

依据 Apple DTS 与 App Sandbox 说明：
- ``/usr/bin/sandbox-exec`` 属于不再推荐的旧机制，自定义 SBPL 不保证跨 macOS 版本永久兼容；
- 因此本后端默认不自动启用，仅在 ``XSGENT_EXPERIMENTAL_MACOS_SEATBELT=1`` 且固定路径
  ``/usr/bin/sandbox-exec`` 原生探测通过时启用，并诚实上报各维度能力；
- 任何参数路径均通过 ``-D`` 参数绑定传递，严禁将原始字符串拼接进 SBPL 文本。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import (
    ConfinedArgv,
    RunnerFailureRule,
    SandboxBackend,
    SandboxCapabilities,
    SandboxExecutionPolicy,
    SandboxUnavailable,
    validated_additional_writable_roots,
    validated_granted_writable_roots,
)

SEATBELT_BIN = Path("/usr/bin/sandbox-exec")
EXPERIMENTAL_OPT_IN_ENV = "XSGENT_EXPERIMENTAL_MACOS_SEATBELT"

_SEATBELT_RUNNER_FAILURE = RunnerFailureRule(
    fatal_signatures=("sandbox-exec:",),
)


def build_seatbelt_profile(
    *,
    writable_param_names: tuple[str, ...],
    deny_network: bool,
) -> str:
    """构造参数化 SBPL 策略（所有路径由 -D 绑定，不直接拼接路径字符串）。"""
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-exec)",
        "(allow process-fork)",
        "(allow signal (target self))",
        "(allow sysctl-read)",
        # 系统基础只读运行依赖
        '(allow file-read* (subpath "/usr"))',
        '(allow file-read* (subpath "/bin"))',
        '(allow file-read* (subpath "/sbin"))',
        '(allow file-read* (subpath "/System"))',
        '(allow file-read* (subpath "/Library"))',
        '(allow file-read* (subpath "/dev"))',
        '(allow file-read* (subpath (param "WORKSPACE_ROOT")))',
        '(allow file-read* (subpath (param "TMP_ROOT")))',
        '(allow file-write* (subpath (param "TMP_ROOT")))',
    ]
    for pname in writable_param_names:
        lines.append(f'(allow file-write* (subpath (param "{pname}")))')
    if not deny_network:
        lines.append("(allow network*)")
    return "\n".join(lines) + "\n"


def probe_seatbelt(timeout: float = 5.0) -> bool:
    """用固定系统路径探测 /usr/bin/sandbox-exec 是否可用（绝不依赖 PATH）。"""
    if sys.platform != "darwin" or not SEATBELT_BIN.is_file():
        return False
    profile = "(version 1)\n(deny default)\n(allow process-exec)\n(allow file-read*)\n"
    try:
        completed = subprocess.run(
            [str(SEATBELT_BIN), "-p", profile, "/usr/bin/true"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0 and "sandbox-exec:" not in completed.stderr.casefold()


class DarwinSeatbeltProvider:
    """macOS 实验性 Seatbelt 后端（需原生探测与显式 opt-in）。"""

    def __init__(self, *, probed: bool = False) -> None:
        # 未经 macOS 原生运行时实测验证的能力绝不静态标为 verified
        self._capabilities = SandboxCapabilities(
            fs_write="partial" if probed else "unverified",
            fs_read="partial" if probed else "unverified",
            network="partial" if probed else "unverified",
            ipc="unverified",
            env_profile="verified",
            process_scope="partial" if probed else "unverified",
            notes=("experimental_seatbelt", "requires_macos_native_ci"),
        )
        self._backend = SandboxBackend(
            name="seatbelt-experimental",
            enforcement="partial",
            detail="macOS sandbox-exec (experimental)",
            capabilities=self._capabilities,
        )

    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
        if policy.mode is SandboxMode.DANGER_FULL_ACCESS:
            if policy.strict_isolation:
                raise SandboxUnavailable("POLICY_UNAVAILABLE：严格隔离不能跳过沙箱")
            return ConfinedArgv(list(argv), "none", (), ())
        if policy.strict_isolation:
            raise SandboxUnavailable("POLICY_UNAVAILABLE：实验性 Seatbelt 尚未验证完整严格隔离")
        if not SEATBELT_BIN.is_file():
            raise SandboxUnavailable("POLICY_UNAVAILABLE：缺少 /usr/bin/sandbox-exec")

        ws_root = policy.workspace_root.resolve()
        tmp_root = (policy.env_tmp_dir or Path("/tmp")).resolve()
        params: dict[str, str] = {
            "WORKSPACE_ROOT": str(ws_root),
            "TMP_ROOT": str(tmp_root),
        }
        writable_names: list[str] = []
        if policy.mode is SandboxMode.WORKSPACE_WRITE:
            writable_names.append("WORKSPACE_ROOT")
            for idx, extra in enumerate(validated_additional_writable_roots(policy)):
                key = f"EXTRA_WRITE_{idx}"
                params[key] = str(extra)
                writable_names.append(key)
        for idx, granted in enumerate(validated_granted_writable_roots(policy)):
            key = f"GRANT_WRITE_{idx}"
            params[key] = str(granted)
            writable_names.append(key)

        deny_net = policy.network_mode == "deny"
        profile = build_seatbelt_profile(
            writable_param_names=tuple(writable_names),
            deny_network=deny_net,
        )
        payload = [str(SEATBELT_BIN), "-p", profile]
        for k, v in params.items():
            payload.extend(["-D", f"{k}={v}"])
        payload.extend(["--", *argv])
        return ConfinedArgv(
            argv=payload,
            enforcement="partial",
            denial_signatures=("operation not permitted", "sandbox", "permission denied"),
            runner_failure_rules=(_SEATBELT_RUNNER_FAILURE,),
        )

    def describe(self) -> SandboxBackend | None:
        return self._backend


def select_darwin_provider() -> DarwinSeatbeltProvider | None:
    """仅在显式开启实验开关且原生探测通过时返回后端；否则 fail-closed 返回 None。"""
    if os.environ.get(EXPERIMENTAL_OPT_IN_ENV, "").strip() not in {"1", "true", "yes"}:
        return None
    if not probe_seatbelt():
        return None
    return DarwinSeatbeltProvider(probed=True)
