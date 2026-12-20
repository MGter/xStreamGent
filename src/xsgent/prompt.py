"""系统提示词：基础说明 + 当前权限状态的运行时说明。"""

from __future__ import annotations

import os  # 判断平台以说明 shell 方言

from xsgent.agent.permissions import PermissionState, SandboxMode  # 权限状态
from xsgent.agent.sandbox_linux import SandboxBackend  # 后端展示信息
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


def _permission_note(
    state: PermissionState,
    sandbox_backend: SandboxBackend | None,
) -> str:
    """按两条轴和当前预设生成运行时说明。"""
    header = (
        f"Current permission: preset={state.preset_name}, "
        f"sandbox={state.sandbox.value}, approval={state.approval.value}."
    )
    if state.sandbox is SandboxMode.READ_ONLY:
        detail = (
            "The sandbox mode is read-only: write_file is denied and run_command may "
            "run but all file writes are blocked by the OS sandbox. To write, request "
            "one-time escalation by passing sandbox_permissions (workspace-write or "
            "danger-full-access) together with justification."
        )
    elif state.sandbox is SandboxMode.WORKSPACE_WRITE:
        detail = (
            "The sandbox mode is workspace-write: writes inside the workspace and /tmp "
            "run without approval. Writes outside are blocked by the sandbox; to go beyond "
            "the workspace, request one-time escalation with sandbox_permissions "
            "(danger-full-access) and justification."
        )
        if state.approval.value == "never":
            detail += (
                " Approval policy is never, so escalation requests are rejected "
                "automatically; stay inside the workspace sandbox."
            )
    else:
        detail = (
            "The sandbox mode is danger-full-access: file tools may access paths outside the "
            "workspace root and approvals are skipped. Use this power carefully."
        )
    backend_note = ""
    if state.sandbox is not SandboxMode.DANGER_FULL_ACCESS:
        if sandbox_backend is None:
            backend_note = (
                " No OS sandbox backend is available: confined commands fail closed; "
                "an approved escalation to danger-full-access is the only way to run "
                "without a sandbox."
            )
        else:
            backend_note = (
                f" OS sandbox backend: {sandbox_backend.name} "
                f"({sandbox_backend.detail or 'no detail'}, "
                f"enforcement={sandbox_backend.enforcement})."
            )
    return f"{header} {detail}{backend_note}{_shell_note()}"


def _shell_note() -> str:
    """告诉模型 run_command 实际用哪种 shell 方言。"""
    if os.name == "nt":
        return (
            " Shell: run_command executes commands via cmd.exe /c on Windows; "
            "use cmd.exe syntax."
        )
    return " Shell: run_command executes commands via bash -c on POSIX."


def build_system_prompt(
    state: PermissionState,
    *,
    agent_name: str = DEFAULT_AGENT_NAME,
    user_name: str = DEFAULT_USER_NAME,
    sandbox_backend: SandboxBackend | None = None,
    goal_note: str | None = None,
    subagent_note: str | None = None,
) -> str:
    """拼接基础提示词（含双方名称）、权限状态说明与可选的目标/子代理说明。"""
    base = SYSTEM_PROMPT.format(agent_name=agent_name, user_name=user_name)
    prompt = f"{base}\n{_permission_note(state, sandbox_backend)}"
    if goal_note:
        prompt += goal_note
    if subagent_note:
        prompt += subagent_note
    return prompt
