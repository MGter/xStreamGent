"""P0 安全与正确性边界回归测试。

覆盖：
1. worktree_apply 组合验证统一经 SandboxedRunner 执行，无沙箱后端时拒绝而非绕过；
2. 写前预览对超过 300 字符的长行截断后，不得误判为完整已读而放行写入；
3. SHA-256 摘要缺失时写前一致性校验 fail-closed，绝不乐观放行；
4. Windows 路径下不保留无用的分页正文与行列表缓存。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.file_state import FileStateTracker
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.tools import ToolContext, ToolRegistry
from xsgent.agent.worktrees import WorktreeStore, register_worktree_tools
from xsgent.errors import ToolError


def test_p0_truncated_long_line_preview_never_marks_complete_read(tmp_path: Path) -> None:
    """单行超过 300 字符的预览会被截断尾部，绝不能标记为完整已读而放行下一次写入。"""
    target = tmp_path / "long_line.txt"
    target.write_text("A" * 420 + "\n", encoding="utf-8")
    tracker = FileStateTracker()

    # 第一次未读写入：拒绝并附带截断预览，但不刷新为完整已读
    with pytest.raises(ToolError) as exc1:
        tracker.check_writable(target, "long_line.txt", root=tmp_path)
    assert "行尾已截断" in str(exc1.value) or "300 字符" in str(exc1.value)
    assert tracker.lookup(target, root=tmp_path) is None

    # 第二次仍然必须拒绝，绝不能因预览放行
    with pytest.raises(ToolError):
        tracker.check_writable(target, "long_line.txt", root=tmp_path)


def test_p0_missing_digest_fails_closed_even_with_same_mtime_and_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SHA-256 摘要缺失时，即便 mtime 和 size 相同、内容已变，写前校验也必须拒绝。"""
    target = tmp_path / "secret.py"
    target.write_text("value = '1111'\n", encoding="utf-8")
    tracker = FileStateTracker()

    # 模拟首次读取时 SHA-256 计算失败
    monkeypatch.setattr(FileStateTracker, "_digest_for", staticmethod(lambda _p: None))
    rec = tracker.record(target, root=tmp_path, total_lines=1)
    assert rec is not None
    assert rec.digest is None

    # 同时间戳、同字节数覆盖内容
    st = target.stat()
    target.write_text("value = '9999'\n", encoding="utf-8")
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))

    with pytest.raises(ToolError, match="摘要"):
        tracker.check_writable(target, "secret.py", root=tmp_path)


def test_p0_windows_does_not_retain_unused_body_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows 保守重读路径下不保留未使用的 cached_text 与 cached_lines。"""
    target = tmp_path / "win.txt"
    text = "line1\nline2\n"
    target.write_text(text, encoding="utf-8")
    tracker = FileStateTracker()

    monkeypatch.setattr("xsgent.agent.file_state.IS_WINDOWS", True)
    rec = tracker.record(
        target,
        root=tmp_path,
        total_lines=2,
        cached_text=text,
        cached_lines=list[str](text.splitlines()),
    )
    assert rec is not None
    assert rec.cached_text is None
    assert rec.cached_lines is None


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=root, check=True)
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)


async def test_p0_worktree_apply_routes_verify_command_through_sandboxed_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """worktree_apply 的 verify_command 必须经 SandboxedRunner 执行，沙箱不可用时返回 denied。"""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _init_git_repo(repo_root)

    store = WorktreeStore(repo_root)
    wt = store.create(label="feat")
    wt_path = Path(wt.path)
    (wt_path / "a.txt").write_text("hello world\n", encoding="utf-8")
    store.finish(wt.id, "update a.txt")

    registry = ToolRegistry(repo_root)
    register_worktree_tools(registry)

    seen_specs: list[Any] = []

    from xsgent.agent.toolchain.runner import RawExecution, SandboxedRunner

    orig_run = SandboxedRunner.run

    async def _spy_run(self: SandboxedRunner, spec: Any, ctx: ToolContext) -> RawExecution:
        seen_specs.append((spec, ctx))
        return await orig_run(self, spec, ctx)

    monkeypatch.setattr(SandboxedRunner, "run", _spy_run)

    # 强制无可用沙箱后端 + WORKSPACE_WRITE 模式：SandboxedRunner 必须拒绝执行而非绕过
    policy = SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=repo_root)
    tool = registry.get("worktree_apply")
    assert tool is not None
    raw = await registry.execute(
        "worktree_apply",
        json.dumps({"worktree_id": wt.id, "verify_command": "echo should_not_bypass"}),
        policy=policy,
    )
    payload = json.loads(raw)
    assert len(seen_specs) == 1
    assert seen_specs[0][0].argv == ["echo", "should_not_bypass"]
    assert payload["composition_check"]["attempted"] is True
    assert payload["composition_check"]["status"] == "denied"
    assert payload["ok"] is False


def test_p0_preview_does_not_certify_content_changed_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "race.txt"
    path.write_text("old\n", encoding="utf-8")
    tracker = FileStateTracker()
    original = FileStateTracker._version
    calls = 0

    def race(target: Path) -> tuple[int, int, int, int]:
        nonlocal calls
        if target == path:
            calls += 1
            if calls == 2:
                # 第二次取版本位于实际有界读取之后：模拟读者与外部写者竞态。
                target.write_text("new unseen text\n", encoding="utf-8")
        return original(target)

    monkeypatch.setattr(FileStateTracker, "_version", staticmethod(race))
    with pytest.raises(ToolError, match="还没有读过"):
        tracker.check_writable(path, path.name, root=tmp_path)
    assert tracker.lookup(path, root=tmp_path) is None
