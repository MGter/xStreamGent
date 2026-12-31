"""PR-3c 分支协调与子会话状态所有权收口模块。

将原本内联在 ``agent/loop.py`` 中的低耦合分支协调、预算/限额计算、部分成果提取、
恢复态探针与子会话解析逻辑收口至此，保持单一真相源与零直接回合 BranchEngine 激活。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from pydantic import ValidationError

from xsgent.agent.branch.schemas import format_branch_note, format_verifier_note
from xsgent.agent.permissions import SandboxMode, effective_child_permission
from xsgent.agent.session import Session, SessionError, create_child_session

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

    from xsgent.agent.branch.engine import BranchHandle

# 取消后等待后台写者结算的宽限（秒）；超出仍有写者→pending_settlement
BRANCH_CLEANUP_GRACE_SECONDS = 1.0


async def settle_branch_writers(
    grace_seconds: float | None = None, *, job_ids: list[str] | None = None
) -> bool:
    """等待后台写者退出；超出清理宽限仍有运行中后台任务返回 True。"""
    grace = BRANCH_CLEANUP_GRACE_SECONDS if grace_seconds is None else grace_seconds
    deadline = time.monotonic() + max(0.0, grace)
    from xsgent.agent import background

    while True:
        candidates = list(background.JOBS.jobs.items())
        if job_ids is not None:
            wanted = set(job_ids)
            candidates = [(jid, job) for jid, job in candidates if jid in wanted]
        running = [jid for jid, job in candidates if getattr(job, "returncode", None) is None]
        if not running:
            return False
        if time.monotonic() >= deadline:
            return True
        await asyncio.sleep(0.02)


def extract_partial_branch_result(child: Session, handle: BranchHandle) -> str:
    """子代理超时或取消时，零 LLM 成本提取已读/已改文件与最后阶段性结论，防止成果归零。"""
    read_files: list[str] = []
    edited_files: list[str] = []
    last_assistant_text = ""
    for msg in getattr(child, "messages", ()) or ():
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            last_assistant_text = content.strip()
        for call in msg.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            name = fn.get("name")
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args)
                except ValueError:
                    continue
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                continue
            path = args.get("path")
            if not isinstance(path, str) or not path:
                continue
            if name in ("read_file", "read_symbol", "outline") and path not in read_files:
                read_files.append(path)
            elif name in ("edit_file", "multi_edit", "write_file") and path not in edited_files:
                edited_files.append(path)

    parts: list[str] = []
    if edited_files:
        parts.append("已修改文件：" + ", ".join(edited_files[:12]))
    if read_files:
        parts.append("已读取文件：" + ", ".join(read_files[:15]))
    if last_assistant_text:
        parts.append("最后阶段性输出：\n" + last_assistant_text[-1200:])
    if not parts:
        return ""
    return (
        f"[部分结果保留 · 分支 @{handle.snapshot.branch_id} 未完整收尾，已提取阶段产出]\n"
        + "\n".join(parts)
    )


def session_has_branch_recovery_state(
    session: Session, *, expected_workers: int | None = None
) -> bool:
    """仅在快照确实不存在或已验证无需恢复时跳过引擎；未知状态须走原恢复路径。"""
    if session.path is None:
        return False
    state_file = session.path.with_suffix("") / "branches" / "state.json"
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            return any(state_file.parent.iterdir())
        except FileNotFoundError:
            return False
        except OSError:
            return True
    except (OSError, ValueError):
        return True
    from xsgent.agent.branch.continuation import Continuation

    if not isinstance(data, dict) or set(data) - set(Continuation.model_fields):
        return True
    try:
        state = Continuation.model_validate(data)
    except ValidationError:
        return True
    if (
        state.session_id != session.id
        or bool(state.branches or state.signals or state.messages)
        or state.external_tokens > 0
        or state.token_usage_unknown
        or state.budget is not None
        or state.mode_default_context is not None
        or expected_workers is None
        or state.workers != expected_workers
    ):
        return True
    try:
        return any(item.name != state_file.name for item in state_file.parent.iterdir())
    except OSError:
        return True


def compute_branch_budget_ms(
    handle: BranchHandle,
    *,
    expert: Any,
    branch_timeout_seconds: float,
    branch_verifier_timeout_seconds: float,
    policy: Any,
) -> tuple[int | None, int | None]:
    """计算分支有效预算 B 与硬上限 H（毫秒）；verifier 与显式短上限优先。"""
    snap = handle.snapshot
    spec = handle.spawn_spec
    is_verifier = handle.reviewer_of is not None or snap.role == "verifier"
    explicit_requested = (
        spec.timeout_seconds
        if (spec is not None and spec.timeout_seconds is not None)
        else (expert.timeout_seconds if expert is not None else None)
    )
    effective = (
        min(float(explicit_requested), branch_timeout_seconds)
        if explicit_requested is not None
        else branch_timeout_seconds
    )
    if is_verifier:
        effective = min(effective, branch_verifier_timeout_seconds)
    ms = max(1, round(effective * 1000))
    hard = ms
    if (
        policy.mode("branch_budget_mode") == "enforce"
        and not is_verifier
        and explicit_requested is None
        and policy.branch_budget_extension_enabled
    ):
        configured_hard = max(0, int(policy.branch_budget_hard_cap_seconds)) * 1000
        if configured_hard > ms:
            hard = min(configured_hard, ms + 600_000)
    return ms, hard


def compute_branch_limits(
    handle: BranchHandle,
    *,
    expert: Any,
    is_verifier: bool,
    max_turns: int,
    subagent_max_turns: int | None,
    branch_timeout_seconds: float,
    branch_verifier_timeout_seconds: float,
    branch_verifier_max_turns: int,
) -> tuple[int, float, float | None]:
    """计算分支子代理的有效回合上限、超时秒数与显式请求超时（verifier 额外受限）。"""
    spec = handle.spawn_spec
    child_max_turns = (
        min(max_turns, subagent_max_turns) if subagent_max_turns is not None else max_turns
    )
    if is_verifier:
        child_max_turns = min(child_max_turns, branch_verifier_max_turns)
    requested_timeout = (
        spec.timeout_seconds
        if (spec is not None and spec.timeout_seconds is not None)
        else (expert.timeout_seconds if expert is not None else None)
    )
    effective_timeout = (
        min(float(requested_timeout), branch_timeout_seconds)
        if requested_timeout is not None
        else branch_timeout_seconds
    )
    if is_verifier:
        effective_timeout = min(effective_timeout, branch_verifier_timeout_seconds)
    return child_max_turns, effective_timeout, requested_timeout


def build_branch_notes(
    handle: BranchHandle,
    *,
    base_notes: list[str],
    is_verifier: bool,
    expert_prompt: str | None = None,
) -> list[str]:
    """组装分支子代理的系统提示补充（角色说明、专家模板与写入范围约束）。"""
    snap = handle.snapshot
    notes = list(base_notes)
    if is_verifier:
        notes.append(
            format_verifier_note(
                snap.branch_id,
                handle.reviewer_of or snap.branch_id,
                acceptance=handle.acceptance,
            )
        )
    else:
        notes.append(format_branch_note(snap.branch_id, hypothesis=snap.hypothesis))
    if expert_prompt is not None:
        notes.append(expert_prompt)
    if snap.write_scopes and not is_verifier:
        scope_lines = "\n".join(f"- `{scope}`" for scope in snap.write_scopes)
        notes.append(
            "\n\n# Write Scope\n"
            "Stay strictly within these assigned file/directory paths when editing or "
            "creating files (read-only inspection outside them is fine):\n" + scope_lines
        )
    return notes


def resolve_or_create_branch_session(
    parent_session: Session,
    handle: BranchHandle,
    initial_messages: list[dict[str, Any]],
    *,
    expert: Any,
    is_read_only_role: bool,
    sandbox_cap: SandboxMode | None,
    parent_reasoning_effort: str | None,
    resolve_child_model: Callable[
        [Session, Any, str | None, str | None],
        tuple[str | None, str | None, str | None, str | None],
    ],
    on_notice: Callable[[str], None],
) -> Session:
    """复用、恢复或新建分支子会话，并同步模型、推理档位与权限上限（单一真相源）。"""
    snap = handle.snapshot
    spec = handle.spawn_spec
    child: Session | None
    restored_child = False
    if isinstance(handle.session_obj, Session):
        child = handle.session_obj
    else:
        child = None
        if parent_session.store is not None:
            try:
                child = parent_session.store.load(snap.child_id)
                restored_child = True
            except SessionError:
                child = None
        if child is None:
            child = create_child_session(
                parent_session,
                label=snap.branch_id,
                session_id=snap.child_id,
                sandbox_cap=sandbox_cap,
            )
            if snap.context_mode == "fork" and initial_messages:
                for msg in initial_messages:
                    child.append_message(cast("ChatCompletionMessageParam", msg))
            if spec is not None and spec.model:
                child.set_model(spec.model)
        else:
            child.subagents = parent_session.subagents
            child.subagent_sessions = parent_session.subagent_sessions
            child.sandbox_cap = sandbox_cap
            child.set_permission_state(
                effective_child_permission(parent_session.permission, sandbox_cap=sandbox_cap)
            )
    assert child is not None
    inherited_model, child_model, child_effort, effort_notice = resolve_child_model(
        parent_session,
        expert,
        snap.model,
        snap.reasoning_effort,
    )
    if effort_notice:
        on_notice(f"[{snap.branch_id}] {effort_notice}")
    if inherited_model is not None and child.model != inherited_model:
        child.set_model(inherited_model)
    if is_read_only_role:
        child.sandbox_cap = sandbox_cap
        child.set_permission_state(
            effective_child_permission(parent_session.permission, sandbox_cap=sandbox_cap)
        )
    if child_effort != parent_reasoning_effort:
        child.set_reasoning_effort(child_effort if child_effort is not None else "auto")
    snap.model = child_model
    snap.reasoning_effort = child_effort
    if child.path is not None:
        snap.child_session_path = str(child.path)
    handle.session_obj = child
    parent_session.subagent_sessions[child.id] = child
    handle.persist()
    if restored_child:
        handle.add_event("resumed", f"加载子会话 {snap.child_id} 继续执行")
        handle.persist()
    return child
