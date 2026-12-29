"""Windows 沙箱 provider：受限令牌 + Low 完整性 + NTFS ACL + Job Object。

与 ``sandbox_linux`` 的 Landlock 后端对应，只限制写类效果：读保持调用者原有权限；
``workspace-write`` 允许写工作区、额外可写根和每次运行创建的私有临时目录；
``read-only`` 不允许任何写入。真正的限制在 ``sandbox_windows_exec`` helper 里通过
Win32 API 完成，这里只负责校验策略并包装 helper 启动参数。
"""

from __future__ import annotations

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
from xsgent.agent.sandbox_windows_exec import (
    HELPER_ERROR_PREFIX,
    HELPER_FAILURE_EXIT,
)

# 写越界在 cmd / Python 子进程里的拒绝方言（英文 + 中文系统）
_WINDOWS_DENIAL_SIGNATURES = (
    "access is denied",
    "permission denied",
    "拒绝访问",
    "权限被拒绝",
    "权限不够",
)
_WINDOWS_RUNNER_FAILURE = RunnerFailureRule(
    fatal_signatures=(HELPER_ERROR_PREFIX,),
    allowed_exit_codes=(HELPER_FAILURE_EXIT,),
)


class WindowsRestrictedTokenProvider:
    """Windows 受限令牌后端；写隔离为 partial（硬链接别名等边界见决策文档）。"""

    def __init__(self) -> None:
        self._backend = SandboxBackend(
            "windows-acl",
            "partial",
            detail="Low IL + Job",
            capabilities=SandboxCapabilities(
                fs_write="partial",
                fs_read="unavailable",
                network="unavailable",
                ipc="unavailable",
                env_profile="verified",
                process_scope="partial",
                notes=("write_only_windows_acl",),
            ),
        )
        self._runner_failure = _WINDOWS_RUNNER_FAILURE

    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
        if policy.mode is SandboxMode.DANGER_FULL_ACCESS:
            if policy.strict_isolation:
                raise SandboxUnavailable("POLICY_UNAVAILABLE：严格隔离不能跳过沙箱")
            return ConfinedArgv(list(argv), "none", (), ())
        if policy.strict_isolation:
            raise SandboxUnavailable(
                "POLICY_UNAVAILABLE：Windows 受限令牌后端仅提供部分文件写约束，"
                "无法满足严格读/网络/IPC隔离策略，拒绝降级执行"
            )
        if not argv:
            raise SandboxUnavailable("命令为空，无法启动")

        workspace = Path(policy.workspace_root)
        if workspace.is_symlink() or workspace.is_junction():
            raise SandboxUnavailable(f"工作区不能是符号链接或目录联接：{workspace}")
        workspace = workspace.resolve()
        if not workspace.exists() or not workspace.is_dir():
            raise SandboxUnavailable(f"工作区不存在或不是目录：{policy.workspace_root}")

        if getattr(sys, "frozen", False):
            # 冻结后的桌面 exe 没有 `-m` 可用：同一个 exe 用 `--sandbox-helper` 充当 helper
            payload = [
                sys.executable,
                "--sandbox-helper",
                "--mode",
                policy.mode.value,
                "--workspace",
                str(workspace),
            ]
        else:
            payload = [
                sys.executable,
                "-m",
                "xsgent.agent.sandbox_windows_exec",
                "--mode",
                policy.mode.value,
                "--workspace",
                str(workspace),
            ]
        if policy.mode is SandboxMode.WORKSPACE_WRITE:
            for extra in validated_additional_writable_roots(policy):
                payload += ["--writable", str(extra)]
        for granted in validated_granted_writable_roots(policy):
            payload += ["--grant-writable", str(granted)]
        payload += ["--", *argv]
        return ConfinedArgv(
            argv=payload,
            enforcement=self._backend.enforcement,
            denial_signatures=_WINDOWS_DENIAL_SIGNATURES,
            runner_failure_rules=(self._runner_failure,),
        )

    def describe(self) -> SandboxBackend | None:
        return self._backend


def probe_windows_sandbox() -> bool:
    """Windows 10/11 都具备受限令牌、Low 完整性与 Job Object；helper 失败会 fail-closed。"""
    return sys.platform == "win32"


def select_windows_provider() -> WindowsRestrictedTokenProvider | None:
    """探测并返回 Windows 后端；非 Windows 返回 None。"""
    return WindowsRestrictedTokenProvider() if probe_windows_sandbox() else None
