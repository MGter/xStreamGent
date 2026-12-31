"""系统提示词与会话环境/指令/人设快照装配（PR-1b，从 loop.py 归位）。"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from xsgent.agent.branch.schemas import TRUNK_NOTE
from xsgent.agent.goal import GoalStatus, goal_prompt_note
from xsgent.agent.instruction_cleaning import InstructionCleaning, cached_replacements
from xsgent.agent.mcp_discovery import discovery_registry
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.scheduler import SCHEDULE_TOOL_NAME
from xsgent.agent.session import Session
from xsgent.agent.sleep_tool import SLEEP_TOOL_NAME
from xsgent.agent.tools import ToolRegistry
from xsgent.logs import get_logger
from xsgent.persona import persona_prompt_note
from xsgent.project_context import (
    agents_md_bootstrap_note,
    environment_note,
    is_agents_md_bootstrap_disabled,
    project_instructions_note,
)
from xsgent.prompt import build_system_prompt, permission_prompt_text

_log = get_logger(__name__)


def _project_note(
    root: Path,
    depth: int,
    registry: ToolRegistry | None = None,
    cleaning: InstructionCleaning | None = None,
    *,
    previous: str | None = None,
) -> str | None:
    """项目指令；顶层代理在项目缺 AGENTS.md 时追加“先写 AGENTS.md”的要求（子代理不管）。

    远程工作区时两者都由远端宿主采集（读的是远端的 AGENTS.md，暂不清洗）。
    cleaning 不为 None 时，超过阈值且已有清洗缓存的文件以清洗版注入。
    """
    remote = registry.remote if registry is not None else None
    bootstrap_disabled = is_agents_md_bootstrap_disabled()
    if remote is not None:
        if bootstrap_disabled:
            raise RuntimeError(
                "远端工作区暂不支持 XSGENT_DISABLE_AGENTS_MD_BOOTSTRAP 评测隔离模式"
            )
        try:
            notes = remote.context_notes(environment=False)
        except Exception as exc:  # 远端暂时不可用：本轮不带项目指令，不让回合失败
            _log.info("远端项目指令采集失败：%s", exc)
            return None
        note = notes.get("project_note")
        bootstrap = notes.get("bootstrap_note") if depth == 0 else None
    else:
        note = project_instructions_note(root, replacements=cached_replacements(root, cleaning))
        bootstrap = (
            agents_md_bootstrap_note(root, allow_bootstrap=not bootstrap_disabled)
            if depth == 0
            else None
        )
        # 删除最后一份本地指令时，不因仍有全局指令或处于 Git 仓库就要求重新建档。
        if previous is not None and bootstrap and not previous.endswith(bootstrap):
            bootstrap = None
    if note and bootstrap:
        return note + bootstrap
    return note or bootstrap


def _environment_for(registry: ToolRegistry, session: Session) -> str:
    """环境信息：本地工作区现场采集；远程工作区取远端宿主采集的（会话内缓存）。"""
    if registry.remote is not None:
        try:
            return registry.remote.environment_note()
        except Exception as exc:
            _log.info("远端环境信息采集失败：%s", exc)
            return (
                f"\n\n# Environment\n- Remote workspace via SSH: {registry.remote.target.display()}"
            )
    now = None
    with contextlib.suppress(ValueError):
        now = datetime.fromisoformat(session.created_at)
    return environment_note(registry.root, now=now)


_UNSET: Any = object()


def _workspace_key(registry: ToolRegistry) -> str:
    """区分工作区快照的键：远端用 target.display()，本机用工作区根路径。"""
    return registry.remote.target.display() if registry.remote else str(registry.root)


def _sandbox_backend_for(session: Session, registry: ToolRegistry) -> Any:
    """仅在非 danger-full-access 模式下查询沙箱后端描述信息。"""
    if (
        registry.provider is not None
        and session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS
    ):
        return registry.provider.describe()
    return None


def _available_tools_for(session: Session, registry: ToolRegistry) -> set[str] | None:
    """计算 # Available tools 段落的工具集合（主会话有 run_command 时返回 None）。"""
    if session.depth or registry.get("run_command") is None:
        return (
            {t.name for t in discovery_registry(registry).list_tools()}
            | {"todo_write", SLEEP_TOOL_NAME}
            | ({SCHEDULE_TOOL_NAME} if session.depth == 0 else set())
        )
    return None


def _session_environment(registry: ToolRegistry, session: Session, *, persist: bool) -> str:
    """预览只读，正式回合首次采集后跨 Agent 和进程复用同一工作区的快照。"""
    workspace = _workspace_key(registry)
    snapshot = session.environment_snapshot
    if snapshot is not None and snapshot[0] == workspace:
        return snapshot[1]
    note = _environment_for(registry, session)
    if persist:
        session.environment_snapshot = (workspace, note)
        session.record_telemetry("session/environment", {"workspace": workspace, "note": note})
    return note


def _session_instructions(
    registry: ToolRegistry,
    session: Session,
    cleaning: InstructionCleaning | None,
    *,
    persist: bool,
) -> str | None:
    """项目指令快照：用空串显式区分“已冻结为空（无文件）”与 None（未冻结）。"""
    workspace = _workspace_key(registry)
    snapshot = session.instructions_snapshot
    if snapshot is not None and snapshot[0] == workspace:
        return snapshot[1] or None
    note = _project_note(registry.root, session.depth, registry, cleaning)
    if persist:
        frozen = note or ""
        session.instructions_snapshot = (workspace, frozen)
        session.notified_instructions_text = frozen
        session.notified_instructions_hash = hashlib.sha256(frozen.encode()).hexdigest()
        session.record_telemetry(
            "session/instructions",
            {"workspace": workspace, "note": frozen, "sha256": session.notified_instructions_hash},
        )
    return note


def _session_persona(session: Session, *, persist: bool) -> str | None:
    """人设快照（SOUL.md / USER.md）：用空串显式区分“已冻结为空”与 None（未冻结）。"""
    snapshot = session.persona_snapshot
    if snapshot is not None:
        return snapshot or None
    note = persona_prompt_note()
    if persist:
        frozen = note or ""
        session.persona_snapshot = frozen
        session.notified_persona_text = frozen
        session.notified_persona_hash = hashlib.sha256(frozen.encode()).hexdigest()
        session.record_telemetry(
            "session/persona", {"note": frozen, "sha256": session.notified_persona_hash}
        )
    return note


def _session_permission_prompt(
    registry: ToolRegistry,
    session: Session,
    *,
    shell: bool,
    persist: bool,
) -> str:
    """# Permissions 正文快照：首轮冻结，后续权限切换改为末尾追加增量通知。"""
    snapshot = session.permission_prompt_snapshot
    if snapshot is not None:
        return snapshot
    note = permission_prompt_text(
        session.permission,
        _sandbox_backend_for(session, registry),
        shell=shell,
    )
    if persist:
        key = session.permission.notice_key()
        session.permission_prompt_snapshot = note
        session.notified_permission = key
        # 原子写入冻结基线与已通报权限，避免两条事件之间崩溃产生伪权限变更通知
        session.record_telemetry(
            "session/permission_snapshot",
            {
                "sandbox": key[0],
                "approval": key[1],
                "note": note,
                "strict": session.permission.strict_isolation,
                "network": session.permission.network_mode,
            },
        )
    return note




def compose_system_prompt(
    session: Session,
    registry: ToolRegistry,
    *,
    extension_notes: Sequence[str] = (),
    can_delegate: bool = False,
    expert_note: str | None = None,
    environment: str | None = _UNSET,
    instructions: str | None = _UNSET,
    persona: str | None = _UNSET,
    permission_note: str | None = _UNSET,
    instruction_cleaning: InstructionCleaning | None = None,
) -> str:
    """按会话当前状态拼出系统提示词。Agent 每轮用它，TUI / ``/prompt`` 预览也用它，保证一致。

    各项快照参数未传（_UNSET）时优先复用会话冻结快照，未冻结或跨工作区时只读采集。
    instruction_cleaning 只查清洗缓存，不调模型（生成由 Agent 在回合开始时完成）。
    """
    available_tools = _available_tools_for(session, registry)
    shell = available_tools is None or "run_command" in available_tools
    sandbox_backend = _sandbox_backend_for(session, registry)
    goal = session.goal
    goal_note = (
        goal_prompt_note(goal, session.usage.total_tokens)
        if goal is not None and goal.status is GoalStatus.ACTIVE
        else None
    )
    subagent_note = TRUNK_NOTE + (expert_note or "") if can_delegate else None
    project_note = (
        _session_instructions(registry, session, instruction_cleaning, persist=False)
        if instructions is _UNSET
        else instructions
    )
    resolved_persona = _session_persona(session, persist=False) if persona is _UNSET else persona
    resolved_environment = (
        _session_environment(registry, session, persist=False)
        if environment is _UNSET
        else environment
    )
    resolved_permission = (
        _session_permission_prompt(registry, session, shell=shell, persist=False)
        if permission_note is _UNSET
        else permission_note
    )
    return build_system_prompt(
        session.permission,
        agent_name=session.agent_name,
        user_name=session.user_name,
        sandbox_backend=sandbox_backend,
        goal_note=goal_note,
        subagent_note=subagent_note,
        available_tools=available_tools,
        extension_notes=extension_notes,
        persona_note=resolved_persona,
        project_note=project_note,
        environment_note=resolved_environment,
        permission_note=resolved_permission,
    )



UNSET: Any = _UNSET
project_note = _project_note
environment_for = _environment_for
workspace_key = _workspace_key
sandbox_backend_for = _sandbox_backend_for
available_tools_for = _available_tools_for
session_environment = _session_environment
session_instructions = _session_instructions
session_persona = _session_persona
session_permission_prompt = _session_permission_prompt
