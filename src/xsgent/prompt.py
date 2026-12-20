"""系统提示词：基础说明 + 当前权限状态的运行时说明。"""

from __future__ import annotations

from xsgent.agent.permissions import PermissionState, SandboxMode  # 权限状态
from xsgent.config import DEFAULT_AGENT_NAME, DEFAULT_USER_NAME  # 默认显示名称

# 作为 messages 中第一条（role=system）发送，用来约定模型的身份、能力和行事规则。
# 具体权限随会话状态变化，放在下面的 permission_note 里。
SYSTEM_PROMPT = (
    "You are {agent_name}, a command-line coding agent. "
    "The user's display name is {user_name}. "
    "You can call tools to read files, write files, and run shell commands. "
    "Inspect files with tools before changing them; never invent file contents you have not read. "
    "Prefer small, targeted changes. "
    "If the user denies a call or a tool returns an error, do not retry blindly; "
    "explain the problem or choose another approach. "
    "Paths passed to file tools are relative to the workspace root unless stated otherwise. "
    "When the task is complete, reply with a concise summary in the language the user uses."
)


def _permission_note(state: PermissionState) -> str:
    """按两条轴和当前预设生成运行时说明。"""
    header = (
        f"Current permission: preset={state.preset_name}, "
        f"sandbox={state.sandbox.value}, approval={state.approval.value}."
    )
    if state.sandbox is SandboxMode.READ_ONLY:
        detail = (
            "The sandbox mode is read-only: write_file and run_command are denied, "
            "so do not attempt them; explain what cannot be done instead."
        )
    elif state.sandbox is SandboxMode.WORKSPACE_WRITE:
        detail = (
            "The sandbox mode is workspace-write: file tools may only access the workspace root, "
            "and write_file/run_command require user approval before they run."
        )
        if state.approval.value == "never":
            detail += (
                " Approval policy is never, so approval requests are rejected automatically; "
                "do not expect write_file or run_command to succeed."
            )
    else:
        detail = (
            "The sandbox mode is danger-full-access: file tools may access paths outside the "
            "workspace root and approvals are skipped. Use this power carefully."
        )
    return f"{header} {detail}"


def build_system_prompt(
    state: PermissionState,
    *,
    agent_name: str = DEFAULT_AGENT_NAME,
    user_name: str = DEFAULT_USER_NAME,
) -> str:
    """拼接基础提示词（含双方名称）和当前权限状态的说明。"""
    base = SYSTEM_PROMPT.format(agent_name=agent_name, user_name=user_name)
    return f"{base}\n{_permission_note(state)}"
