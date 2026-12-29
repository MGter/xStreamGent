"""0037 PR0B：requested_network 与 effective_network 语义统一及文档回归测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from xsgent.agent.permissions import (
    ApprovalPolicy,
    PermissionState,
    SandboxMode,
    describe_network_enforcement,
)
from xsgent.agent.sandbox_linux import SandboxBackend, SandboxCapabilities
from xsgent.app.turns import format_network_status, permission_limits_text
from xsgent.prompt import permission_prompt_text


class _StaticProvider:
    def __init__(self, backend: SandboxBackend | None) -> None:
        self._backend = backend

    def describe(self) -> SandboxBackend | None:
        return self._backend


def _verified_bwrap() -> SandboxBackend:
    return SandboxBackend(
        name="bwrap",
        enforcement="full",
        capabilities=SandboxCapabilities(
            fs_write="verified",
            fs_read="verified",
            network="verified",
            ipc="verified",
            env_profile="verified",
            process_scope="verified",
        ),
    )


def _unverified_bwrap() -> SandboxBackend:
    return SandboxBackend(
        name="bwrap",
        enforcement="full",
        capabilities=SandboxCapabilities(
            fs_write="unverified",
            fs_read="unverified",
            network="unverified",
            ipc="unverified",
            env_profile="verified",
            process_scope="unverified",
        ),
    )


def _landlock() -> SandboxBackend:
    return SandboxBackend(
        name="landlock",
        enforcement="partial",
        capabilities=SandboxCapabilities(
            fs_write="verified",
            fs_read="partial",
            network="unavailable",
            ipc="unavailable",
            env_profile="verified",
            process_scope="partial",
        ),
    )


def _windows_acl() -> SandboxBackend:
    return SandboxBackend(
        name="windows-acl",
        enforcement="partial",
        capabilities=SandboxCapabilities(
            fs_write="partial",
            fs_read="unavailable",
            network="unavailable",
            ipc="unavailable",
            env_profile="verified",
            process_scope="partial",
        ),
    )


def _macos_seatbelt() -> SandboxBackend:
    return SandboxBackend(
        name="macos-seatbelt",
        enforcement="partial",
        capabilities=SandboxCapabilities(
            fs_write="partial",
            fs_read="partial",
            network="partial",
            ipc="unverified",
            env_profile="verified",
            process_scope="unverified",
        ),
    )


@pytest.mark.parametrize(
    ("state", "backend", "expected_effective", "expected_fragment"),
    [
        # 兼容模式 + deny：Linux/Windows 必须诚实显示 not-enforced，不冒充已禁网
        (
            PermissionState(sandbox=SandboxMode.WORKSPACE_WRITE, network_mode="deny"),
            _verified_bwrap(),
            "not-enforced",
            "未启用",
        ),
        (
            PermissionState(sandbox=SandboxMode.WORKSPACE_WRITE, network_mode="deny"),
            _landlock(),
            "not-enforced",
            "未启用",
        ),
        (
            PermissionState(sandbox=SandboxMode.WORKSPACE_WRITE, network_mode="deny"),
            _windows_acl(),
            "not-enforced",
            "未启用",
        ),
        # 兼容模式 + macOS：实验性请求断网，未验证，不标 verified
        (
            PermissionState(sandbox=SandboxMode.WORKSPACE_WRITE, network_mode="deny"),
            _macos_seatbelt(),
            "unknown",
            "未验证",
        ),
        # 兼容模式 + 未知/空后端：unknown，不能由 enforcement=full 推出已禁网
        (
            PermissionState(sandbox=SandboxMode.WORKSPACE_WRITE, network_mode="deny"),
            SandboxBackend(name="custom-unknown", enforcement="full"),
            "unknown",
            "未知后端",
        ),
        (
            PermissionState(sandbox=SandboxMode.WORKSPACE_WRITE, network_mode="deny"),
            None,
            "unknown",
            "未知",
        ),
        # strict + deny + 已验证 bwrap -> enforced-deny
        (
            PermissionState(
                sandbox=SandboxMode.WORKSPACE_WRITE,
                network_mode="deny",
                strict_isolation=True,
            ),
            _verified_bwrap(),
            "enforced-deny",
            "失败拒绝执行",
        ),
        # strict + deny + 未验证 bwrap / landlock / windows / macos / None -> unavailable
        (
            PermissionState(
                sandbox=SandboxMode.WORKSPACE_WRITE,
                network_mode="deny",
                strict_isolation=True,
            ),
            _unverified_bwrap(),
            "unavailable",
            "失败拒绝执行",
        ),
        (
            PermissionState(
                sandbox=SandboxMode.WORKSPACE_WRITE,
                network_mode="deny",
                strict_isolation=True,
            ),
            _landlock(),
            "unavailable",
            "失败拒绝执行",
        ),
        (
            PermissionState(
                sandbox=SandboxMode.WORKSPACE_WRITE,
                network_mode="deny",
                strict_isolation=True,
            ),
            _windows_acl(),
            "unavailable",
            "失败拒绝执行",
        ),
        (
            PermissionState(
                sandbox=SandboxMode.WORKSPACE_WRITE,
                network_mode="deny",
                strict_isolation=True,
            ),
            None,
            "unavailable",
            "失败拒绝执行",
        ),
        # strict + allow -> user-allowed（整条网络轴，非限定域名）
        (
            PermissionState(
                sandbox=SandboxMode.WORKSPACE_WRITE,
                network_mode="allow",
                strict_isolation=True,
            ),
            _verified_bwrap(),
            "user-allowed",
            "非限定域名",
        ),
        # danger-full-access -> not-enforced
        (
            PermissionState(
                sandbox=SandboxMode.DANGER_FULL_ACCESS,
                approval=ApprovalPolicy.NEVER,
                network_mode="deny",
            ),
            _verified_bwrap(),
            "not-enforced",
            "未启用",
        ),
    ],
)
def test_pr0b_describe_network_enforcement_matrix(
    state: PermissionState,
    backend: SandboxBackend | None,
    expected_effective: str,
    expected_fragment: str,
) -> None:
    """五类后端 × strict/compat × allow/deny 的网络状态推导不得将兼容 deny 误报为已禁网。"""
    view = describe_network_enforcement(state, backend)
    assert view.requested_network == state.network_mode
    assert view.effective_network == expected_effective
    assert expected_fragment in view.summary


def test_pr0b_turns_and_prompt_surface_effective_network() -> None:
    """turns.py 展示函数与 prompt.py 均显式区分 requested_network 与 effective_network。"""
    compat = PermissionState(sandbox=SandboxMode.WORKSPACE_WRITE, network_mode="deny")
    compat_text = format_network_status(compat, _StaticProvider(_verified_bwrap()))  # type: ignore[arg-type]
    assert "请求网络：deny" in compat_text
    assert "有效网络状态：not-enforced" in compat_text

    strict_ok = PermissionState(
        sandbox=SandboxMode.WORKSPACE_WRITE,
        network_mode="deny",
        strict_isolation=True,
    )
    limits_ok = permission_limits_text(strict_ok, _StaticProvider(_verified_bwrap()))  # type: ignore[arg-type]
    assert "实际网络=enforced-deny" in limits_ok

    prompt_ok = permission_prompt_text(strict_ok, _verified_bwrap())
    assert "requested_network=deny" in prompt_ok
    assert "effective_network=enforced-deny" in prompt_ok

    prompt_unavail = permission_prompt_text(strict_ok, _landlock())
    assert "effective_network=unavailable" in prompt_unavail


def test_pr0b_docs_updated_and_license_untouched() -> None:
    """README 已更新 0036 过时描述，docs/usage 含严格网络语义，且不擅自创建 LICENSE。"""
    repo_root = Path(__file__).resolve().parents[1]
    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    assert "0036 的 P0 优先，尚未实现" not in readme
    assert "未提供 LICENSE" in readme
    assert not (repo_root / "LICENSE").exists()

    usage = (repo_root / "docs" / "usage.md").read_text(encoding="utf-8")
    assert "strict-on" in usage
    assert "effective_network" in usage


@pytest.mark.parametrize("network", ["allow", "deny"])
def test_pr0b_incomplete_strict_backend_never_claims_effective_network(network: str) -> None:
    from typing import Literal, cast

    state = PermissionState(
        strict_isolation=True, network_mode=cast(Literal["allow", "deny"], network)
    )
    incomplete = SandboxBackend(
        "fixture",
        "partial",
        capabilities=SandboxCapabilities(network="verified", ipc="unavailable"),
    )
    assert describe_network_enforcement(state, incomplete).effective_network == "unavailable"
    assert describe_network_enforcement(state, None).effective_network == "unavailable"


def test_pr0b_real_seatbelt_backend_name_is_reported_as_experimental() -> None:
    from xsgent.agent.sandbox_darwin import DarwinSeatbeltProvider

    view = describe_network_enforcement(PermissionState(), DarwinSeatbeltProvider().describe())
    assert view.effective_network == "unknown"
    assert "实验性" in view.summary


def test_pr0b_old_remote_capability_claim_is_not_a_strict_proof() -> None:
    from xsgent.remote.client import RemoteWorkspace
    from xsgent.remote.protocol import backend_to_json

    remote = object.__new__(RemoteWorkspace)
    remote.hello = {"policy_version": 1, "backend": backend_to_json(_verified_bwrap())}
    assert (
        describe_network_enforcement(
            PermissionState(strict_isolation=True), remote.backend
        ).effective_network
        == "unavailable"
    )
    remote.hello["policy_version"] = 2
    assert (
        describe_network_enforcement(
            PermissionState(strict_isolation=True), remote.backend
        ).effective_network
        == "enforced-deny"
    )
