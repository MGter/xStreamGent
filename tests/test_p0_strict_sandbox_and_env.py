"""第一轮（P0 #1–#4）严格沙箱接线、远端/Windows 拒绝降级、敏感目录校验与执行链环境分级测试。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.kernel.security import SecurityGate
from xsgent.agent.permissions import (
    ApprovalPolicy,
    PermissionState,
    SandboxMode,
    effective_child_permission,
    with_network_access,
    with_strict_isolation,
)
from xsgent.agent.process_environment import build_launcher_env, build_target_env
from xsgent.agent.sandbox_linux import (
    BwrapProvider,
    LandlockProvider,
    SandboxExecutionPolicy,
    SandboxUnavailable,
    resolve_xsgent_home,
    validate_strict_mount_root,
    validated_additional_writable_roots,
    validated_granted_writable_roots,
)
from xsgent.agent.sandbox_windows import WindowsRestrictedTokenProvider
from xsgent.agent.toolchain.merge_queue import _combo_context
from xsgent.agent.tools import ToolContext, ToolError, ToolRegistry
from xsgent.remote.client import RemoteWorkspace
from xsgent.remote.host import Host
from xsgent.remote.protocol import PROTOCOL_POLICY_VERSION, policy_to_json

# ---------------------------------------------------------------------------
# P0-1: 严格沙箱与独立网络授权接入真实入口
# ---------------------------------------------------------------------------


def test_p0_1_permission_network_and_strict_are_orthogonal(tmp_path: Path) -> None:
    """网络默认拒绝，网络授权与写权限独立控制，子会话继承严格隔离且可单独收紧网络。"""
    base = PermissionState()
    assert base.sandbox is SandboxMode.WORKSPACE_WRITE
    assert base.network_mode == "deny"
    assert base.strict_isolation is False

    strict_only = with_strict_isolation(base, enabled=True)
    assert strict_only.strict_isolation is True
    assert strict_only.network_mode == "deny"
    assert strict_only.sandbox is SandboxMode.WORKSPACE_WRITE
    assert "strict=on" in strict_only.describe()

    net_allowed = with_network_access(strict_only, allow=True)
    assert net_allowed.network_mode == "allow"
    assert net_allowed.sandbox is SandboxMode.WORKSPACE_WRITE
    assert "network=allow" in net_allowed.describe()

    child = effective_child_permission(
        net_allowed, sandbox_cap=SandboxMode.READ_ONLY, network_cap="deny"
    )
    assert child.sandbox is SandboxMode.READ_ONLY
    assert child.network_mode == "deny"
    assert child.strict_isolation is True


def test_p0_1_security_gate_registry_and_merge_queue_propagate_strict_policy(
    tmp_path: Path,
) -> None:
    """SecurityGate、ToolRegistry、fork 与 merge_queue 透传严格沙箱与网络模式。"""
    ro_dir = tmp_path / "docs"
    ro_dir.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()

    class _DummySession:
        id = "s-p0"
        depth = 0
        sandbox_cap = None
        permission = PermissionState(
            sandbox=SandboxMode.WORKSPACE_WRITE,
            approval=ApprovalPolicy.ASK,
            network_mode="deny",
            strict_isolation=True,
        )

        def private_tmp_dir(self, *, create: bool = False) -> Path | None:
            return None

    gate = SecurityGate(
        approval_service=None,
        permission_rules=(),
        workspace_root=ws,
        readonly_roots=(ro_dir,),
    )
    pol = gate.build_sandbox_policy(mode=SandboxMode.WORKSPACE_WRITE, session=_DummySession())
    assert pol.strict_isolation is True
    assert pol.network_mode == "deny"
    assert pol.read_only_roots == (ro_dir,)

    # 独立放行网络而不改变写模式
    pol_net = gate.build_sandbox_policy(
        mode=SandboxMode.READ_ONLY, session=_DummySession(), network_mode="allow"
    )
    assert pol_net.mode is SandboxMode.READ_ONLY
    assert pol_net.network_mode == "allow"
    assert pol_net.strict_isolation is True

    # ToolRegistry / fork / merge_queue _combo_context
    reg = ToolRegistry(
        ws,
        readonly_roots=(ro_dir,),
        strict_isolation=True,
        network_mode="deny",
    )
    assert reg.default_policy().strict_isolation is True
    assert reg.default_policy().network_mode == "deny"
    assert reg.default_policy().read_only_roots == (ro_dir,)

    forked = reg.fork()
    assert forked.default_policy().strict_isolation is True
    assert forked.default_policy().network_mode == "deny"

    combo_dir = tmp_path / "combo"
    combo_dir.mkdir()
    combo_ctx = _combo_context(
        ToolContext(root=ws, policy=pol),
        combo_dir,
        tmp_path / "spill",
    )
    assert combo_ctx.effective_policy.strict_isolation is True
    assert combo_ctx.effective_policy.network_mode == "deny"
    assert combo_ctx.effective_policy.read_only_roots == (ro_dir,)


# ---------------------------------------------------------------------------
# P0-2: Windows fail-closed 与远端 RPC 执行前校验
# ---------------------------------------------------------------------------


def test_p0_2_windows_provider_honest_capabilities_and_strict_fail_closed(
    tmp_path: Path,
) -> None:
    """Windows 受限令牌后端必须诚实声明能力并在 strict_isolation=True 时明确拒绝降级。"""
    provider = WindowsRestrictedTokenProvider()
    desc = provider.describe()
    assert desc is not None
    assert desc.capabilities is not None
    assert desc.capabilities.fs_write == "partial"
    assert desc.capabilities.fs_read == "unavailable"
    assert desc.capabilities.network == "unavailable"
    assert desc.capabilities.ipc == "unavailable"

    strict_policy = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        strict_isolation=True,
        network_mode="deny",
    )
    with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
        provider.confine(["cmd", "/c", "echo hi"], strict_policy)


@pytest.mark.asyncio
async def test_p0_2_remote_host_and_client_reject_unsupported_strict_policy_before_exec(
    tmp_path: Path,
) -> None:
    """远端 Host 与 Client 在实际执行前校验版本与能力，不支持时明确 fail-closed。"""
    # 1. Host 侧挂 LandlockProvider（不支持严格隔离）
    reg = ToolRegistry(tmp_path, provider=LandlockProvider(abi=3))
    host = Host(tmp_path, registry=reg)
    hello = await host.handle("hello", {})
    assert hello["policy_version"] == PROTOCOL_POLICY_VERSION
    assert hello["backend"]["capabilities"]["network"] == "unavailable"

    strict_pol = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        strict_isolation=True,
        network_mode="deny",
    )
    with pytest.raises(ToolError, match="POLICY_UNAVAILABLE"):
        await host.handle(
            "execute",
            {
                "name": "run_command",
                "arguments": '{"command":"echo hi"}',
                "policy": policy_to_json(strict_pol),
            },
        )

    # 2. Client 侧面对旧版 v1 节点：连 RPC call 都不应发出，直接 fail-closed
    client = object.__new__(RemoteWorkspace)
    client.hello = {"protocol": 1, "policy_version": 1, "backend": None}
    called = False

    async def _should_not_be_called(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("旧版节点严格隔离请求不应发出 RPC")

    client.call = _should_not_be_called  # type: ignore[method-assign]
    with pytest.raises(ToolError, match="POLICY_UNAVAILABLE"):
        await client.execute_structured(
            "run_command", '{"command":"echo hi"}', policy_to_json(strict_pol)
        )
    assert called is False


# ---------------------------------------------------------------------------
# P0-3: 统一敏感目录和挂载根校验（合成目录 + 符号链接 + 实际 XSGENT_HOME）
# ---------------------------------------------------------------------------


def test_p0_3_unified_sensitive_and_mount_root_validation_with_synthetic_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """使用合成目录验证 HOME 祖先、实际 XSGENT_HOME、凭据子目录、路径别名与符号链接全部被拒绝。"""
    synth_root = tmp_path / "synth"
    fake_users = synth_root / "users"
    fake_home = fake_users / "alice"
    fake_xsg = synth_root / "custom_xsgent_home"
    fake_ssh = fake_home / ".ssh"
    fake_ws = fake_home / "projects" / "app"
    for d in (fake_users, fake_home, fake_xsg, fake_ssh, fake_ws):
        d.mkdir(parents=True)

    # 符号链接别名指向敏感目录
    link_to_xsg = fake_ws / "link_xsg"
    link_to_xsg.symlink_to(fake_xsg)
    link_to_ssh = fake_ws / "link_ssh"
    link_to_ssh.symlink_to(fake_ssh)
    alias_parent = synth_root / "alias_projects"
    alias_parent.symlink_to(fake_home / "projects")

    env = {"XSGENT_HOME": str(fake_xsg)}
    assert resolve_xsgent_home(env, home_dir=fake_home) == fake_xsg.resolve()

    # 合法工作区通过
    assert (
        validate_strict_mount_root(fake_ws, home_dir=fake_home, env=env)
        == fake_ws.resolve()
    )

    # 1. HOME 本身与 HOME 的祖先目录（/users、synth、/）必须拒绝
    for forbidden in (fake_home, fake_users, synth_root, Path("/")):
        with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
            validate_strict_mount_root(forbidden, home_dir=fake_home, env=env)

    # 2. 实际 XSGENT_HOME 及其子目录必须拒绝
    xsg_sub = fake_xsg / "sessions"
    xsg_sub.mkdir()
    for forbidden in (fake_xsg, xsg_sub):
        with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
            validate_strict_mount_root(forbidden, home_dir=fake_home, env=env)

    # 3. 敏感凭据目录（.ssh）与符号链接别名必须拒绝
    for forbidden in (fake_ssh, link_to_xsg, link_to_ssh):
        with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
            validate_strict_mount_root(forbidden, home_dir=fake_home, env=env)

    # 4. 祖先含符号链接的路径别名在 reject_ancestor_symlinks=True 时必须拒绝
    with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
        validate_strict_mount_root(
            alias_parent / "app",
            home_dir=fake_home,
            env=env,
            reject_ancestor_symlinks=True,
        )

    # 5. 额外可写根、授权可写根与 BwrapProvider._confine_strict 同样受此校验保护
    monkeypatch.setenv("XSGENT_HOME", str(fake_xsg))
    bad_add = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=fake_ws,
        additional_writable_roots=(fake_xsg,),
        strict_isolation=True,
    )
    with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
        validated_additional_writable_roots(bad_add)

    bad_grant = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=fake_ws,
        granted_writable_roots=(fake_xsg,),
        strict_isolation=True,
    )
    with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
        validated_granted_writable_roots(bad_grant)

    bad_ro = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=fake_ws,
        read_only_roots=(fake_xsg,),
        strict_isolation=True,
    )
    with pytest.raises(SandboxUnavailable, match="POLICY_UNAVAILABLE"):
        BwrapProvider()._confine_strict(["echo", "ok"], bad_ro)


# ---------------------------------------------------------------------------
# P0-4: 执行链信任分级、launcher vs target 区分、overrides 严格收紧
# ---------------------------------------------------------------------------


def test_p0_4_target_overrides_cannot_relax_isolation_or_inject_hijack_vars(
    tmp_path: Path,
) -> None:
    """build_target_env 必须阻止 overrides 覆盖隔离路径、注入控制面或动态加载器劫持变量。"""
    priv_home = tmp_path / "priv_home"
    priv_tmp = tmp_path / "priv_tmp"
    res = build_target_env(
        profile="model_exec",
        base_env={"PATH": "/usr/bin", "LD_PRELOAD": "/evil.so", "OPENAI_API_KEY": "sk-1"},
        env_tmp_dir=priv_tmp,
        private_home=priv_home,
        strict_home=True,
        overrides={
            "HOME": "/root",
            "TMPDIR": "/tmp",
            "LD_PRELOAD": "/evil2.so",
            "PYTHONPATH": "/evil_py",
            "XSGENT_WEB_TOKEN": "leak",
            "XSGENT_CUSTOM_FLAG": "1",
            "OPENAI_API_KEY": "sk-override",
            "SAFE_CUSTOM_FLAG": "ok",
        },
    )
    assert res.env["HOME"] == str(priv_home)
    assert res.env["TMPDIR"] == str(priv_tmp)
    assert res.env["SAFE_CUSTOM_FLAG"] == "ok"
    for blocked in (
        "LD_PRELOAD",
        "PYTHONPATH",
        "XSGENT_WEB_TOKEN",
        "XSGENT_CUSTOM_FLAG",
        "OPENAI_API_KEY",
    ):
        assert blocked not in res.env
    assert "HOME" in res.rejected_override_keys
    assert "TMPDIR" in res.rejected_override_keys
    assert "LD_PRELOAD" in res.rejected_override_keys
    assert "XSGENT_CUSTOM_FLAG" in res.rejected_override_keys

    # hook profile 仅允许 XSGENT_HOOK_EVENT / XSGENT_HOOK_NAME
    hook_res = build_target_env(
        profile="hook",
        base_env={"PATH": "/usr/bin", "OPENAI_API_KEY": "sk-hook-secret"},
        overrides={
            "XSGENT_HOOK_EVENT": "pre_tool",
            "XSGENT_HOOK_NAME": "lint",
            "XSGENT_WEB_TOKEN": "forbidden",
        },
    )
    assert hook_res.env["XSGENT_HOOK_EVENT"] == "pre_tool"
    assert hook_res.env["XSGENT_HOOK_NAME"] == "lint"
    assert "XSGENT_WEB_TOKEN" not in hook_res.env
    assert "OPENAI_API_KEY" not in hook_res.env


def test_p0_4_launcher_profiles_trust_tiers() -> None:
    """launcher profile 按信任分级放行最小启动器变量，同时一律剥离 LLM 凭据与控制面密钥。"""
    base = {
        "PATH": "/usr/bin",
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
        "DOCKER_HOST": "unix:///var/run/docker.sock",
        "OPENAI_API_KEY": "sk-secret",
        "XSGENT_WEB_TOKEN": "web-tok",
    }
    ssh_env = build_launcher_env(profile="ssh_launcher", base_env=base)
    assert ssh_env["SSH_AUTH_SOCK"] == "/tmp/agent.sock"
    assert "DOCKER_HOST" not in ssh_env
    assert "OPENAI_API_KEY" not in ssh_env
    assert "XSGENT_WEB_TOKEN" not in ssh_env

    docker_env = build_launcher_env(profile="container", base_env=base)
    assert docker_env["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert "SSH_AUTH_SOCK" not in docker_env
    assert "OPENAI_API_KEY" not in docker_env

    ro_env = build_launcher_env(
        profile="host_readonly", base_env=base, overrides={"GIT_OPTIONAL_LOCKS": "0"}
    )
    assert ro_env["GIT_OPTIONAL_LOCKS"] == "0"
    assert "SSH_AUTH_SOCK" not in ro_env
    assert "DOCKER_HOST" not in ro_env
    assert "OPENAI_API_KEY" not in ro_env


def test_p0_4_extended_execution_chain_ast_guard() -> None:
    """AST 守卫：hooks、media、container、ssh、data_tool 与 remote host 均已接入白名单构造器。"""
    repo_root = Path(__file__).resolve().parents[1]
    expected = {
        "src/xsgent/extensions/features.py": "build_target_env",
        "src/xsgent/extensions/builtin/media.py": "build_target_env",
        "src/xsgent/agent/data_tool.py": "build_target_env",
        "src/xsgent/extensions/builtin/container.py": "build_launcher_env",
        "src/xsgent/agent/ssh_tool.py": "build_launcher_env",
        "src/xsgent/remote/host.py": "build_launcher_env",
    }
    for rel, fn_name in expected.items():
        path = repo_root / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        calls: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn: Any = node.func
                if isinstance(fn, ast.Name):
                    calls.add(fn.id)
                elif isinstance(fn, ast.Attribute):
                    calls.add(fn.attr)
        assert fn_name in calls, f"{rel} 未调用 {fn_name}"
