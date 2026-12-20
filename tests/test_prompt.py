"""系统提示词的单元测试：每种权限模式都要在提示词里说清楚。"""

from __future__ import annotations

from gent.agent.permissions import PermissionMode
from gent.prompt import build_system_prompt


def test_prompt_mentions_each_permission_mode() -> None:
    """不同权限模式生成不同的说明，模型才能知道当前能做什么。"""
    read_only = build_system_prompt(PermissionMode.READ_ONLY)
    assert "read-only" in read_only
    assert "write_file and run_command are denied" in read_only

    workspace = build_system_prompt(PermissionMode.WORKSPACE_WRITE)
    assert "workspace-write" in workspace
    assert "require user approval" in workspace

    danger = build_system_prompt(PermissionMode.DANGER_FULL_ACCESS)
    assert "danger-full-access" in danger
    assert "outside the workspace root" in danger

    # 三份提示词都以同一段基础说明开头，但彼此不同
    assert read_only.startswith(workspace.split("\n")[0])
    assert len({read_only, workspace, danger}) == 3
