"""0036 SEC-2/SEC-3/SEC-4：沙箱五维能力矩阵、严格 bwrap、Landlock 与远程 v2 测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_darwin import (
    DarwinSeatbeltProvider,
    build_seatbelt_profile,
    select_darwin_provider,
)
from xsgent.agent.sandbox_linux import (
    BwrapProvider,
    LandlockProvider,
    SandboxBackend,
    SandboxCapabilities,
    SandboxExecutionPolicy,
    SandboxUnavailable,
)
from xsgent.remote.protocol import (
    PROTOCOL_POLICY_VERSION,
    backend_from_json,
    backend_to_json,
    policy_from_json,
    policy_to_json,
    validate_remote_strict_capability,
)


def test_sandbox_capabilities_matrix_and_legacy_backend_equality() -> None:
    """SandboxCapabilities 支持序列化往返，且 SandboxBackend 保持历史相等语义。"""
    caps = SandboxCapabilities(
        fs_write="verified",
        fs_read="verified",
        network="verified",
        ipc="verified",
        env_profile="verified",
        process_scope="verified",
        notes=("strict bwrap",),
    )
    roundtrip = SandboxCapabilities.from_dict(caps.to_dict())
    assert roundtrip == caps

    # 兼容历史断言：BwrapProvider().describe() == SandboxBackend("bwrap", "full")
    bwrap_desc = BwrapProvider().describe()
    assert bwrap_desc is not None
    assert bwrap_desc == SandboxBackend("bwrap", "full")
    assert bwrap_desc.capabilities is not None
    # 未经实机探活时必须诚实报告 unverified，不得静态标为 verified
    assert bwrap_desc.capabilities.fs_write == "unverified"
    probed = BwrapProvider(capabilities=caps).describe()
    assert probed is not None and probed.capabilities is not None
    assert probed.capabilities.fs_write == "verified"


def test_bwrap_strict_isolation_flags_and_fail_closed_home_workspace(tmp_path: Path) -> None:
    """严格模式 bwrap 必须启用 PID/IPC/env/net 隔离、最小只读挂载，并拒绝 $HOME 或 / 工作区。"""
    provider = BwrapProvider(
        capabilities=SandboxCapabilities(
            fs_write="verified",
            fs_read="verified",
            network="verified",
            ipc="verified",
            env_profile="verified",
            process_scope="verified",
        )
    )
    policy_deny = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        strict_isolation=True,
        network_mode="deny",
    )
    confined = provider.confine(["echo", "ok"], policy_deny)
    argv = confined.argv
    assert "--unshare-pid" in argv
    assert "--unshare-ipc" in argv
    assert "--clearenv" in argv
    assert "--unshare-net" in argv
    # 严禁回退到全根只读挂载
    for i in range(len(argv) - 2):
        assert not (argv[i] == "--ro-bind" and argv[i + 1] == "/" and argv[i + 2] == "/")

    policy_allow_net = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        strict_isolation=True,
        network_mode="allow",
    )
    confined_net = provider.confine(["echo", "ok"], policy_allow_net)
    assert "--unshare-net" not in confined_net.argv
    assert "--clearenv" in confined_net.argv

    # 工作区为宿主 HOME 或 / 必须 fail-closed
    for unsafe_root in (Path.home(), Path("/")):
        bad_policy = SandboxExecutionPolicy(
            mode=SandboxMode.WORKSPACE_WRITE,
            workspace_root=unsafe_root,
            strict_isolation=True,
        )
        with pytest.raises(SandboxUnavailable):
            provider.confine(["echo", "ok"], bad_policy)


def test_landlock_honest_capabilities_and_strict_fail_closed(tmp_path: Path) -> None:
    """Landlock 必须诚实声明 network/ipc=unavailable，且在 strict_isolation=True 时拒绝降级。"""
    provider = LandlockProvider(abi=3)
    desc = provider.describe()
    assert desc is not None
    assert desc.capabilities is not None
    assert desc.capabilities.fs_read == "partial"
    assert desc.capabilities.network == "unavailable"
    assert desc.capabilities.ipc == "unavailable"

    strict_policy = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        strict_isolation=True,
    )
    with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
        provider.confine(["echo", "ok"], strict_policy)


def test_remote_protocol_v2_roundtrip_and_strict_capability_gate(tmp_path: Path) -> None:
    """远程协议 v2 完整传输新策略字段；严格模式对 v1 节点或缺失能力 fail-closed。"""
    assert PROTOCOL_POLICY_VERSION == 2
    ro_dir = tmp_path / "ro"
    policy = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        network_mode="deny",
        strict_isolation=True,
        read_only_roots=(ro_dir,),
        env_profile="model_exec",
    )
    encoded = policy_to_json(policy)
    assert encoded["policy_version"] == 2
    assert encoded["network_mode"] == "deny"
    assert encoded["strict_isolation"] is True
    assert encoded["env_profile"] == "model_exec"

    decoded = policy_from_json(encoded)
    assert decoded.network_mode == "deny"
    assert decoded.strict_isolation is True
    assert decoded.env_profile == "model_exec"
    assert decoded.read_only_roots == (ro_dir,)

    # Legacy v1 peer -> fail-closed
    with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
        validate_remote_strict_capability(policy, None, peer_policy_version=1)

    # v2 peer with unavailable network -> fail-closed when network_mode=deny
    weak_backend = SandboxBackend(
        name="landlock",
        enforcement="partial",
        capabilities=SandboxCapabilities(
            fs_write="verified",
            fs_read="partial",
            network="unavailable",
            ipc="unavailable",
            env_profile="verified",
            process_scope="verified",
        ),
    )
    with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
        validate_remote_strict_capability(policy, weak_backend, peer_policy_version=2)

    # v2 peer with full verified capabilities -> pass & JSON roundtrip
    strong_backend = SandboxBackend(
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
    rt_backend = backend_from_json(backend_to_json(strong_backend))
    assert rt_backend is not None and rt_backend.capabilities == strong_backend.capabilities
    validate_remote_strict_capability(policy, rt_backend, peer_policy_version=2)


def test_darwin_seatbelt_opt_in_and_parameterized_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS Seatbelt 默认关闭（fail-closed），仅显式开启实验开关才启用且使用 -D 参数化。"""
    monkeypatch.delenv("XSGENT_EXPERIMENTAL_MACOS_SEATBELT", raising=False)
    assert select_darwin_provider() is None

    profile_deny = build_seatbelt_profile(
        writable_param_names=("WORKSPACE_ROOT",),
        deny_network=True,
    )
    assert "(deny default)" in profile_deny
    assert "(allow network*)" not in profile_deny
    assert '(param "WORKSPACE_ROOT")' in profile_deny
    assert str(tmp_path) not in profile_deny

    profile_allow = build_seatbelt_profile(
        writable_param_names=("WORKSPACE_ROOT",),
        deny_network=False,
    )
    assert "(allow network*)" in profile_allow

    # 在 Linux 容器中缺少 /usr/bin/sandbox-exec 时必须 fail-closed
    provider = DarwinSeatbeltProvider()
    policy = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        network_mode="deny",
        strict_isolation=True,
    )
    with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
        provider.confine(["echo", "ok"], policy)
