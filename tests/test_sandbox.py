"""Linux 沙箱：策略校验、后端探测、失败分类与真实 Landlock 集成测试。"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent import sandbox_linux
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import (
    BwrapProvider,
    ConfinedArgv,
    ConfinedFailure,
    LandlockProvider,
    RunnerFailureRule,
    SandboxBackend,
    SandboxExecutionPolicy,
    SandboxUnavailable,
    classify_failure,
    probe_landlock,
    reset_sandbox_probe_cache,
    select_sandbox_provider,
    validated_additional_writable_roots,
)
from xsgent.agent.tools import ToolError, build_default_registry, shell_argv


def _policy(**kwargs: Any) -> SandboxExecutionPolicy:
    return SandboxExecutionPolicy(**kwargs)


def test_additional_writable_roots_must_be_real_directories(tmp_path: Path) -> None:
    """额外可写根缺失、不是目录或是符号链接都要拒绝。"""
    policy = _policy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        additional_writable_roots=(tmp_path / "missing",),
    )
    with pytest.raises(SandboxUnavailable, match="不存在"):
        validated_additional_writable_roots(policy)

    file_path = tmp_path / "file.txt"
    file_path.write_text("x", encoding="utf-8")
    policy = _policy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        additional_writable_roots=(file_path,),
    )
    with pytest.raises(SandboxUnavailable, match="不是目录"):
        validated_additional_writable_roots(policy)

    # 只读模式忽略额外可写根，不报错
    policy = _policy(
        mode=SandboxMode.READ_ONLY,
        workspace_root=tmp_path,
        additional_writable_roots=(tmp_path / "missing",),
    )
    assert validated_additional_writable_roots(policy) == ()


def test_additional_writable_root_symlink_is_rejected(tmp_path: Path) -> None:
    """待写入的额外可写根是符号链接时要拒绝（无符号链接权限的 Windows 跳过）。"""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"当前环境无法创建符号链接：{exc}")
    policy = _policy(
        mode=SandboxMode.WORKSPACE_WRITE,
        workspace_root=tmp_path,
        additional_writable_roots=(link,),
    )
    with pytest.raises(SandboxUnavailable, match="符号链接"):
        validated_additional_writable_roots(policy)


def test_classify_failure_prefers_runner_failure_over_denial() -> None:
    """runner 失败优先于沙箱拒绝方言；普通非零退出单独分类。"""
    confined = ConfinedArgv(
        argv=["fake"],
        enforcement="full",
        denial_signatures=("permission denied",),
        runner_failure_rules=(
            RunnerFailureRule(
                fatal_signatures=("runner boom",),
                allowed_exit_codes=(125,),
            ),
        ),
    )
    assert (
        classify_failure(confined, 125, "runner boom: permission denied")
        is ConfinedFailure.RUNNER_FAILURE
    )
    assert classify_failure(confined, 125, "permission denied") is ConfinedFailure.DENIED
    assert classify_failure(confined, 2, "ordinary failure") is ConfinedFailure.COMMAND_FAILED
    assert classify_failure(confined, 0, "runner boom") is ConfinedFailure.COMMAND_FAILED


@pytest.mark.skipif(sys.platform != "linux", reason="沙箱探测仅在 Linux 上启用")
def test_probe_selection_order_and_cache(monkeypatch: Any) -> None:
    """bwrap 优先；探测失败降级 Landlock；结果在进程内缓存。"""
    calls = {"bwrap": 0, "landlock": 0}

    def fake_bwrap() -> bool:
        calls["bwrap"] += 1
        return False

    def fake_landlock() -> int:
        calls["landlock"] += 1
        return 8

    monkeypatch.setattr(sandbox_linux, "probe_bwrap", fake_bwrap)
    monkeypatch.setattr(sandbox_linux, "probe_landlock", fake_landlock)
    reset_sandbox_probe_cache()
    try:
        first = select_sandbox_provider()
        second = select_sandbox_provider()
    finally:
        reset_sandbox_probe_cache()

    assert isinstance(first, LandlockProvider)
    assert first is second
    assert calls == {"bwrap": 1, "landlock": 1}

    monkeypatch.setattr(sandbox_linux, "probe_bwrap", lambda: True)
    reset_sandbox_probe_cache()
    try:
        assert isinstance(select_sandbox_provider(), BwrapProvider)
    finally:
        reset_sandbox_probe_cache()


@pytest.mark.skipif(sys.platform == "linux", reason="Linux 上由后端探测决定")
def test_non_linux_platform_without_backend_returns_none(monkeypatch: Any) -> None:
    """既不是 Linux 也不是 Windows 的平台（如 macOS）暂无沙箱后端。"""
    if sys.platform == "win32":
        pytest.skip("Windows 已有受限令牌后端")
    reset_sandbox_probe_cache()
    try:
        assert select_sandbox_provider() is None
    finally:
        reset_sandbox_probe_cache()


def test_provider_backend_description() -> None:
    """后端展示包含名称、ABI 与 enforcement；旧 ABI 为 partial。"""
    full = LandlockProvider(8).describe()
    partial = LandlockProvider(1).describe()
    bwrap = BwrapProvider().describe()
    assert full is not None and full.enforcement == "full"
    assert full.detail == "ABI 8"
    assert partial is not None and partial.enforcement == "partial"
    assert bwrap == SandboxBackend("bwrap", "full")
    assert full is not None and "完整强制执行" in full.label
    assert partial is not None and "部分强制执行" in partial.label


def test_probe_bwrap_rules(monkeypatch: Any) -> None:
    """探测规则：非零退出或 stderr 出现 bwrap: 即不可用。"""
    from xsgent.agent import sandbox_linux

    class _Done:
        def __init__(self, returncode: int, stderr: str) -> None:
            self.returncode = returncode
            self.stderr = stderr
            self.stdout = ""

    monkeypatch.setattr(sandbox_linux.subprocess, "run", lambda *a, **k: _Done(1, ""))
    assert sandbox_linux.probe_bwrap() is False
    monkeypatch.setattr(
        sandbox_linux.subprocess, "run", lambda *a, **k: _Done(0, "bwrap: setting up uid map")
    )
    assert sandbox_linux.probe_bwrap() is False
    monkeypatch.setattr(sandbox_linux.subprocess, "run", lambda *a, **k: _Done(0, ""))
    assert sandbox_linux.probe_bwrap() is True


def test_bwrap_confine_builds_mounts(tmp_path: Path) -> None:
    """bwrap profile：只读挂载宿主树，workspace-write 额外挂 tmpfs 和可写根。"""
    provider = BwrapProvider()
    argv = ["bash", "-c", "echo hi"]
    read_only = provider.confine(argv, _policy(mode=SandboxMode.READ_ONLY, workspace_root=tmp_path))
    assert read_only.argv[:3] == ["bwrap", "--ro-bind", "/"]
    assert "--tmpfs" not in read_only.argv
    assert read_only.argv[-3:] == argv

    workspace = provider.confine(
        argv, _policy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path)
    )
    assert "--tmpfs" in workspace.argv
    bind_at = workspace.argv.index("--bind")
    assert workspace.argv[bind_at + 1] == str(tmp_path.resolve())


class _FakeProvider:
    def __init__(
        self,
        argv: list[str],
        *,
        denial_signatures: tuple[str, ...] = ("permission denied",),
        runner_rules: tuple[RunnerFailureRule, ...] = (),
    ) -> None:
        self.argv = argv
        self.denial_signatures = denial_signatures
        self.runner_rules = runner_rules
        self.seen: list[tuple[list[str], SandboxExecutionPolicy]] = []

    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
        self.seen.append((list(argv), policy))
        return ConfinedArgv(
            argv=self.argv,
            enforcement="full",
            denial_signatures=self.denial_signatures,
            runner_failure_rules=self.runner_rules,
        )

    def describe(self) -> SandboxBackend | None:
        return SandboxBackend("fake", "full")


async def test_fake_provider_hit_is_reported_as_denied(tmp_path: Path) -> None:
    """provider 包装后的命令命中拒绝方言时返回统一标记。"""
    deny = "import sys; sys.stderr.write('permission denied\\n'); sys.exit(1)"
    provider = _FakeProvider([sys.executable, "-c", deny])
    registry = build_default_registry(tmp_path, provider=provider)

    with pytest.raises(ToolError, match="command-write-denied under workspace-write"):
        await registry.execute("run_command", json.dumps({"command": "ignored"}))
    assert provider.seen
    assert provider.seen[0][0] == shell_argv("ignored")


async def test_fake_provider_runner_failure_is_distinct(tmp_path: Path) -> None:
    """runner 失败不会被误报成沙箱拒绝。"""
    rule = RunnerFailureRule(fatal_signatures=("runner boom",), allowed_exit_codes=(125,))
    boom = "import sys; sys.stderr.write('runner boom: permission denied\\n'); sys.exit(125)"
    provider = _FakeProvider([sys.executable, "-c", boom], runner_rules=(rule,))
    registry = build_default_registry(tmp_path, provider=provider)

    with pytest.raises(ToolError, match="沙箱启动失败") as excinfo:
        await registry.execute("run_command", json.dumps({"command": "ignored"}))
    assert "command-write-denied" not in str(excinfo.value)


def test_landlock_available() -> None:
    """本机应至少能探测到 Landlock；不可用时给出清晰 skip 信息。"""
    if probe_landlock() is None:
        pytest.skip("本机没有可用的 Landlock")


landlock_abi = probe_landlock()
requires_landlock = pytest.mark.skipif(landlock_abi is None, reason="本机没有可用的 Landlock")


@requires_landlock
async def test_landlock_workspace_write_and_outside_denial(tmp_path: Path) -> None:
    """真实 Landlock：工作区内写入成功，工作区外写入被拒。"""
    assert landlock_abi is not None
    workspace = tmp_path / "ws"
    workspace.mkdir()
    # pytest 的 tmp_path 在 /tmp 下，而 workspace-write 明确允许写 /tmp；
    # 用 $HOME 下的唯一路径验证真正的工作区外写入被拒绝。
    outside = Path.home() / f".xsgent-sandbox-outside-{uuid.uuid4().hex}.txt"
    provider = LandlockProvider(landlock_abi)
    registry = build_default_registry(workspace, provider=provider)
    policy = _policy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=workspace)

    result = await registry.execute(
        "run_command",
        json.dumps({"command": "echo inside > a.txt; cat a.txt"}),
        policy=policy,
    )
    assert result.startswith("退出码：0")
    assert "inside" in result
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "inside\n"

    try:
        with pytest.raises(ToolError, match="command-write-denied under workspace-write"):
            await registry.execute(
                "run_command",
                json.dumps({"command": f"echo bad > {outside}"}),
                policy=policy,
            )
        assert not outside.exists()
    finally:
        outside.unlink(missing_ok=True)


@requires_landlock
async def test_landlock_read_only_blocks_writes_but_runs_commands(tmp_path: Path) -> None:
    """真实 Landlock：read-only 下命令可跑，文件写入被内核拒绝。"""
    assert landlock_abi is not None
    provider = LandlockProvider(landlock_abi)
    registry = build_default_registry(tmp_path, provider=provider)
    policy = _policy(mode=SandboxMode.READ_ONLY, workspace_root=tmp_path)

    result = await registry.execute(
        "run_command", json.dumps({"command": "echo ok"}), policy=policy
    )
    assert result.startswith("退出码：0")
    assert "ok" in result

    with pytest.raises(ToolError, match="command-write-denied under read-only"):
        await registry.execute(
            "run_command",
            json.dumps({"command": "echo x > blocked.txt"}),
            policy=policy,
        )
    assert not (tmp_path / "blocked.txt").exists()


@requires_landlock
async def test_landlock_timeout_kills_process_group(tmp_path: Path) -> None:
    """沙箱包装后的超时命令仍会被整组杀掉。"""
    assert landlock_abi is not None
    provider = LandlockProvider(landlock_abi)
    registry = build_default_registry(tmp_path, command_timeout=0.2, provider=provider)
    policy = _policy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path)

    with pytest.raises(ToolError, match="超时"):
        await registry.execute("run_command", json.dumps({"command": "sleep 5"}), policy=policy)
