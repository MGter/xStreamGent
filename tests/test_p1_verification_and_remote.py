"""P1-1 回归测试：统一候选快照（覆盖已跟踪测试数据文件 + worktree 验证期间改动返回未知）。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from xsgent.agent.toolchain.baseline import compute_snapshot
from xsgent.agent.toolchain.runner import RawExecution
from xsgent.agent.worktrees import WorktreeStore


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=root, check=True)
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "fixture.json").write_text('{"expected": 1}\n', encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)


def test_p1_candidate_snapshot_includes_tracked_test_data_files(tmp_path: Path) -> None:
    """统一候选快照必须覆盖已跟踪的测试数据文件（如 .json/.txt），改动后快照必须变化。"""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)

    snap_before = compute_snapshot(repo_root)
    (repo_root / "tests" / "fixture.json").write_text('{"expected": 2}\n', encoding="utf-8")
    snap_after = compute_snapshot(repo_root)
    assert snap_before != snap_after


def test_p1_worktree_composition_check_marks_unknown_when_source_mutates_mid_verify(
    tmp_path: Path,
) -> None:
    """合入后验证期间若修改源文件，即便命令返回退出码 0，结论也必须为 unknown 且 ok=False。"""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_repo(repo_root)

    store = WorktreeStore(repo_root)
    wt = store.create(label="feat")
    (Path(wt.path) / "app.py").write_text("x = 2\n", encoding="utf-8")
    store.finish(wt.id, "update app.py")

    def _mutating_verify(argv: list[str], root: Path, timeout: float) -> RawExecution:
        # 模拟验证执行期间有人修改了 Python 源文件
        (root / "app.py").write_text("x = 999\n", encoding="utf-8")
        return RawExecution(argv=argv, cwd=str(root), exit_code=0, stdout="1 passed\n")

    result = store.apply(
        wt.id,
        verify_command="pytest -q",
        verify_executor=_mutating_verify,
    )
    assert result["ok"] is False
    assert result["composition_check"]["status"] == "unknown"
    assert "输入发生变化" in (result["composition_check"]["reason"] or "")


@pytest.mark.asyncio
async def test_p1_remote_rpc_propagates_structured_exit_code_and_evidence(tmp_path: Path) -> None:
    """远端 run_command 退出码为 1 时，本地元信息/结果/结算必须一致标为 FAILED。"""
    import json

    from xsgent.agent.kernel.tool_runtime import finalize_tool_result
    from xsgent.agent.settlement import ToolCallState, terminal_state_for_status
    from xsgent.agent.telemetry import ReasonCode, ToolExecMeta, ToolStatus
    from xsgent.agent.tools import CURRENT_TELEMETRY
    from xsgent.remote.host import Host
    from xsgent.remote.registry import build_remote_registry
    from xsgent.remote.target import RemoteTarget

    host = Host(tmp_path)

    class _LoopbackWorkspace:
        def __init__(self, target_host: Host) -> None:
            self._host = target_host
            self.root = target_host.root
            self.target = RemoteTarget(host="mock-remote", path=str(target_host.root))
            self.backend = None
            self.tool_names = [t.name for t in target_host.registry.list_tools()]
            self.is_windows_remote = False
            self.remote_os = "linux"
            self.root_remote = target_host.root.as_posix()

        async def execute_structured(self, name: str, arguments: str, policy: dict | None):
            payload = await self._host.handle(
                "execute",
                {"name": name, "arguments": arguments, "policy": policy, "structured": True},
            )
            return str(payload["output"]), payload["meta"]

    registry = build_remote_registry(_LoopbackWorkspace(host))  # type: ignore[arg-type]

    meta = ToolExecMeta()
    token = CURRENT_TELEMETRY.set(meta)
    try:
        output = await registry.execute(
            "run_command",
            json.dumps({"command": f'"{sys.executable}" -c "import sys; print(123); sys.exit(1)"'}),
        )
    finally:
        CURRENT_TELEMETRY.reset(token)

    result = finalize_tool_result("run_command", output, meta)
    assert meta.cmd is not None
    assert meta.cmd.exit_code == 1
    assert result.status is ToolStatus.FAILED
    assert result.reason_code is ReasonCode.NONZERO_EXIT
    assert result.ok is False
    assert terminal_state_for_status(result.status) is ToolCallState.FAILED


@pytest.mark.asyncio
async def test_p1_remote_legacy_plain_string_marks_unknown_or_failed(tmp_path: Path) -> None:
    """旧版纯文本远端协议缺少结构化元信息时：非零退出标失败，其余明确标 UNKNOWN 而非 OK。"""
    import json

    from xsgent.agent.kernel.tool_runtime import finalize_tool_result
    from xsgent.agent.settlement import ToolCallState, terminal_state_for_status
    from xsgent.agent.telemetry import ReasonCode, ToolExecMeta, ToolStatus
    from xsgent.agent.tools import CURRENT_TELEMETRY
    from xsgent.remote.host import Host
    from xsgent.remote.registry import build_remote_registry
    from xsgent.remote.target import RemoteTarget

    host = Host(tmp_path)

    class _LegacyPlainWorkspace:
        def __init__(self, target_host: Host) -> None:
            self._host = target_host
            self.root = target_host.root
            self.target = RemoteTarget(host="legacy-remote", path=str(target_host.root))
            self.backend = None
            self.tool_names = [t.name for t in target_host.registry.list_tools()]
            self.is_windows_remote = False
            self.remote_os = "linux"
            self.root_remote = target_host.root.as_posix()

        async def execute(self, name: str, arguments: str, policy: dict | None) -> str:
            # 模拟旧版远端 host：不识别 structured，只回裸字符串
            return str(
                await self._host.handle(
                    "execute",
                    {"name": name, "arguments": arguments, "policy": policy},
                )
            )

    registry = build_remote_registry(_LegacyPlainWorkspace(host))  # type: ignore[arg-type]

    # 1. 旧协议普通返回（无结构化状态）-> 必须明确标 UNKNOWN，不能假装 OK
    meta_unknown = ToolExecMeta()
    token = CURRENT_TELEMETRY.set(meta_unknown)
    try:
        out_ok = await registry.execute("run_command", json.dumps({"command": "echo hi"}))
    finally:
        CURRENT_TELEMETRY.reset(token)
    res_unknown = finalize_tool_result("run_command", out_ok, meta_unknown)
    assert res_unknown.status is ToolStatus.UNKNOWN
    assert res_unknown.reason_code is ReasonCode.REMOTE_UNSTRUCTURED
    assert res_unknown.ok is False
    assert terminal_state_for_status(res_unknown.status) is ToolCallState.UNKNOWN

    # 2. 旧协议返回带非零退出码文本 -> 仍能识别为 FAILED
    meta_fail = ToolExecMeta()
    token = CURRENT_TELEMETRY.set(meta_fail)
    try:
        out_fail = await registry.execute(
            "run_command",
            json.dumps({"command": f'"{sys.executable}" -c "import sys; sys.exit(2)"'})
        )
    finally:
        CURRENT_TELEMETRY.reset(token)
    res_fail = finalize_tool_result("run_command", out_fail, meta_fail)
    assert res_fail.status is ToolStatus.FAILED
    assert res_fail.reason_code is ReasonCode.NONZERO_EXIT
    assert meta_fail.cmd is not None and meta_fail.cmd.exit_code == 2


def test_snapshot_large_file_change_with_same_mtime(tmp_path: Path) -> None:
    import os

    data = tmp_path / "fixture.bin"
    data.write_bytes(b"a" * (5 * 1024 * 1024))
    before = data.stat()
    snap = compute_snapshot(tmp_path)
    with data.open("r+b") as handle:
        handle.write(b"b")
    os.utime(data, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert compute_snapshot(tmp_path) != snap
