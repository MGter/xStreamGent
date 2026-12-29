"""权限持久化、严格隔离门禁与合成路径回归，不访问真实凭据或外网。"""

from __future__ import annotations

from pathlib import Path

import pytest

from xsgent.agent.kernel.security import SecurityGate
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.process_environment import build_target_env
from xsgent.agent.sandbox_linux import (
    BwrapProvider,
    SandboxBackend,
    SandboxCapabilities,
    SandboxExecutionPolicy,
    SandboxUnavailable,
    validate_strict_mount_root,
)
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import ToolError, build_default_registry
from xsgent.remote.protocol import validate_remote_strict_capability


def test_permission_roundtrip_preserves_isolation_and_denies_danger(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    assert session.set_permission("strict-on")
    assert session.set_permission("network-allow")
    session.set_permission("read-only")
    session.record_permission_notified(session.permission)
    reloaded = SessionStore(tmp_path / "sessions").load(session.id)
    assert reloaded.permission.strict_isolation
    assert reloaded.permission.network_mode == "allow"
    assert reloaded.permission.sandbox == SandboxMode.READ_ONLY
    assert reloaded.notified_permission == reloaded.permission.notice_key()
    with pytest.raises(ValueError, match="严格隔离"):
        reloaded.set_permission("danger-full-access")
    assert reloaded.permission.strict_isolation
    reloaded.set_permission("strict-off")
    assert reloaded.permission.network_mode == "deny"
    reloaded.set_permission("danger-full-access")
    again = SessionStore(tmp_path / "sessions").load(session.id)
    assert not again.permission.strict_isolation
    assert again.permission.sandbox == SandboxMode.DANGER_FULL_ACCESS


def test_role_temp_is_not_control_plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    control = tmp_path / "control"
    monkeypatch.setenv("XSGENT_HOME", str(control))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    session = SessionStore(control / "sessions").create(workspace, depth=1)
    session.set_permission("read-only")
    session.set_permission("strict-on")
    gate = SecurityGate(approval_service=None, permission_rules=(), workspace_root=workspace)
    policy = gate.build_sandbox_policy(mode=SandboxMode.READ_ONLY, session=session)
    assert policy.env_tmp_dir is not None
    assert not policy.env_tmp_dir.is_relative_to(control)
    assert policy.env_tmp_dir in policy.granted_writable_roots
    assert validate_strict_mount_root(policy.env_tmp_dir) == policy.env_tmp_dir.resolve()
    with pytest.raises(SandboxUnavailable, match="严格隔离"):
        gate.build_sandbox_policy(mode=SandboxMode.DANGER_FULL_ACCESS, session=session)


def test_sensitive_ancestor_and_extra_allowlist_never_relax_isolation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config = home / ".config"
    config.mkdir(parents=True)
    with pytest.raises(SandboxUnavailable):
        validate_strict_mount_root(config, home_dir=home, xsgent_home=tmp_path / "control")
    for win in (False, True):
        env = build_target_env(
            base_env={"HOME": "fixture", "USERPROFILE": "fixture", "PATH": "fixture"},
            strict_home=True,
            extra_allowlist=("HOME", "USERPROFILE"),
            is_windows=win,
        )
        assert {"HOME", "USERPROFILE"}.isdisjoint(env.env)
    caps = SandboxCapabilities(fs_read="unverified")
    assert SandboxCapabilities.from_dict(caps.to_dict()) == caps


@pytest.mark.parametrize(
    "missing", ["fs_write", "fs_read", "ipc", "env_profile", "process_scope", "network"]
)
def test_every_required_remote_capability_is_checked(tmp_path: Path, missing: str) -> None:
    fields: dict[str, str] = dict.fromkeys(
        ("fs_write", "fs_read", "network", "ipc", "env_profile", "process_scope"), "verified"
    )
    fields[missing] = "unavailable"
    caps = SandboxCapabilities.from_dict(fields)
    policy = SandboxExecutionPolicy(SandboxMode.WORKSPACE_WRITE, tmp_path, strict_isolation=True)
    with pytest.raises(SandboxUnavailable, match=missing):
        validate_remote_strict_capability(
            policy, SandboxBackend("fixture", "full", capabilities=caps), peer_policy_version=2
        )


async def test_strict_real_registry_blocks_unverified_and_host_tools(tmp_path: Path) -> None:
    reg = build_default_registry(
        tmp_path,
        provider=BwrapProvider(),
        strict_isolation=True,
    )
    with pytest.raises(ToolError, match="POLICY_UNAVAILABLE"):
        await reg.execute("run_command", '{"command":"echo fixture"}')
    caps = SandboxCapabilities(
        fs_write="verified",
        fs_read="verified",
        network="verified",
        ipc="verified",
        env_profile="verified",
        process_scope="verified",
    )
    reg = build_default_registry(
        tmp_path,
        provider=BwrapProvider(capabilities=caps),
        strict_isolation=True,
    )
    with pytest.raises(ToolError, match="POLICY_UNAVAILABLE"):
        await reg.execute("ssh_exec", '{"host":"fixture","command":"true"}')
