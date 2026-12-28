"""P0 加固回归测试：缓存权限前置校验 + 防外部竞态原子写入。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from xsgent.agent import tools
from xsgent.agent.approval import ApprovalService
from xsgent.agent.kernel import SecurityGate, ToolRuntime, WorkspaceState
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import (
    EditFileArgs,
    ReadFileArgs,
    ToolContext,
    ToolError,
    WriteFileArgs,
    build_default_registry,
)
from xsgent.llm import ToolCall


async def test_p0_downgraded_policy_never_hits_read_cache_outside_workspace(
    tmp_path: Path,
) -> None:
    """从完整权限降级为工作区权限后，之前读过的工作区外文件绝不能命中读缓存短路。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret outside content\n", encoding="utf-8")

    store = SessionStore(tmp_path / "sessions")
    session = store.create(workspace)
    registry = build_default_registry(workspace, confine_to_root=False)
    ws = WorkspaceState(root=workspace, tracker=registry.files)
    sec = SecurityGate(
        approval_service=ApprovalService(session, []),
        permission_rules=(),
        workspace_root=workspace,
    )
    runtime = ToolRuntime(workspace=ws, security=sec)

    # 1. 在 DANGER_FULL_ACCESS 下读取工作区外文件并写入读缓存
    call1 = ToolCall(id="c1", name="read_file", arguments=json.dumps({"path": str(outside)}))
    res1 = await runtime.execute_tool_call(
        call1,
        session=session,
        mode=SandboxMode.DANGER_FULL_ACCESS,
        executor=registry,
        is_in_context=lambda _: True,
    )
    assert "secret outside content" in res1

    # 2. 降级为 WORKSPACE_WRITE：必须先查权限、不准短路命中缓存，走真实执行器拒绝
    call2 = ToolCall(id="c2", name="read_file", arguments=json.dumps({"path": str(outside)}))
    res2 = await runtime.execute_tool_call(
        call2,
        session=session,
        mode=SandboxMode.WORKSPACE_WRITE,
        executor=registry,
        is_in_context=lambda cid: cid == "c1",
    )
    assert "未重复读取" not in res2
    assert "路径越界" in res2


async def test_p0_atomic_write_aborts_on_concurrent_external_modification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写前摘要通过后、提交替换前若文件被外部修改，必须中止覆盖并清理临时文件。"""
    target = tmp_path / "app.py"
    target.write_text("x = 1\n", encoding="utf-8")
    registry = build_default_registry(tmp_path)
    ctx = ToolContext(root=tmp_path, files=registry.files)

    await tools._read_file(ReadFileArgs(path="app.py"), ctx)

    # 模拟写前 check_writable 第一次通过后，在 os.replace 前外部进程修改了文件
    orig_check = registry.files.check_writable
    calls = {"n": 0}

    def _racy_check(path: Path, raw_path: str, *, root: Path | None = None) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            orig_check(path, raw_path, root=root)
            # 第一次校验刚通过，外部进程立刻改写磁盘内容
            path.write_text("x = 999  # external edit\n", encoding="utf-8")
            return
        orig_check(path, raw_path, root=root)

    monkeypatch.setattr(registry.files, "check_writable", _racy_check)

    with pytest.raises(ToolError, match="修改过"):
        await tools._write_file(WriteFileArgs(path="app.py", content="x = 2\n"), ctx)

    # 外部进程写入的内容完好无损，且没有残留临时文件
    assert target.read_text(encoding="utf-8") == "x = 999  # external edit\n"
    leftover_tmps = list(tmp_path.glob("*.xsgent.tmp"))
    assert leftover_tmps == []

    # edit_file 同样受保护
    calls["n"] = 0
    monkeypatch.setattr(registry.files, "check_writable", orig_check)
    await tools._read_file(ReadFileArgs(path="app.py"), ctx)
    monkeypatch.setattr(registry.files, "check_writable", _racy_check)

    with pytest.raises(ToolError, match="修改过"):
        await tools._edit_file(
            EditFileArgs(path="app.py", old_string="x = 999", new_string="x = 3"),
            ctx,
        )
    assert list(tmp_path.glob("*.xsgent.tmp")) == []
