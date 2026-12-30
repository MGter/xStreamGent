"""Worktree 工具执行与收尾桥接（PR-2，从 loop.py 归位，不传递 Agent 整对象）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from pydantic import ValidationError

from xsgent.agent.kernel import SecurityGate
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import Session
from xsgent.agent.tools import ToolRegistry
from xsgent.agent.worktrees import (
    ERR_CONFLICT,
    WorktreeApplyArgs,
    WorktreeDiffArgs,
    WorktreeError,
    WorktreeIdArgs,
    WorktreeListArgs,
    WorktreeRecord,
    WorktreeRmArgs,
    WorktreeStore,
    apply_worktree_with_policy,
    format_worktree_list,
)
from xsgent.llm import ToolCall


async def close_worktree(
    store: WorktreeStore,
    worktree: Any,
    label: str,
    description: str,
) -> tuple[str, dict[str, Any] | None]:
    """子代理结束：用 WorktreeStore.finish 提交改动或回收空树，返回 (结构化提示, 遥测摘要)。"""
    wt_id = worktree.id if isinstance(worktree, WorktreeRecord) else worktree.path.name
    try:
        rec = await asyncio.to_thread(
            store.finish,
            wt_id,
            f"xsgent {label}: {description}",
            auto_discard_empty=True,
        )
    except (WorktreeError, OSError) as exc:
        return f"\n\n[worktree] 提交 {wt_id} 失败：{exc}", None
    summary: dict[str, Any] = {
        "id": rec.id,
        "branch": rec.branch,
        "state": rec.state,
        "changed_files": len(rec.changed_files),
        "out_of_scope_files": list(rec.out_of_scope_files),
        "merged": rec.state == "merged",
        "conflict": rec.state == "conflict",
        "empty_discarded": rec.state == "discarded",
    }
    if rec.state == "discarded":
        return f"\n\n[worktree] {rec.id} 没有改动文件，已自动回收。", summary
    oos_note = (
        f"\n⚠ 越界文件：{', '.join(rec.out_of_scope_files)}" if rec.out_of_scope_files else ""
    )
    note = (
        f"\n\n[worktree] 改动已提交：worktree_id={rec.id}"
        f"（分支 {rec.branch}，未合入主工作区）\n"
        f"{rec.diff_stat}{oos_note}\n"
        f'审阅：worktree_diff(worktree_id="{rec.id}") · '
        f'状态/重叠：worktree_status(worktree_id="{rec.id}") · '
        f'合并：worktree_apply(worktree_id="{rec.id}", check_only=true)'
    )
    return note, summary


async def execute_worktree_tool(
    store: WorktreeStore,
    call: ToolCall,
    session: Session,
    *,
    registry: ToolRegistry,
    security: SecurityGate,
    post_apply_cmd: str | None,
    trace_fields: Callable[..., dict[str, Any]],
) -> str:
    """执行 worktree_list / status / diff / apply / rm 正交小工具。"""
    if session.permission.strict_isolation:
        return "错误：POLICY_UNAVAILABLE：严格隔离暂不支持宿主 worktree 操作"
    raw = call.arguments or "{}"
    mode = session.permission.sandbox
    try:
        if call.name == "worktree_list":
            args = WorktreeListArgs.model_validate_json(raw)
            rows = await asyncio.to_thread(store.list, include_all=args.all)
            return format_worktree_list(rows)
        if call.name == "worktree_status":
            args = WorktreeIdArgs.model_validate_json(raw)
            data = await asyncio.to_thread(store.status, args.worktree_id)
            return json.dumps(data, ensure_ascii=False, indent=2)
        if call.name == "worktree_diff":
            args = WorktreeDiffArgs.model_validate_json(raw)
            data = await asyncio.to_thread(
                store.diff,
                args.worktree_id,
                stat_only=args.stat_only,
                max_bytes=args.max_bytes,
            )
            parts = [f"worktree {data['id']} ({data['state']}) {data['branch']}"]
            if data["stat"]:
                parts.append(data["stat"])
            if data["out_of_scope_files"]:
                parts.append(f"⚠ 越界文件：{', '.join(data['out_of_scope_files'])}")
            if data["diff"]:
                parts.append(data["diff"])
            if data["truncated"]:
                parts.append(f"[已截断] {data['next_action']}")
            return "\n\n".join(parts)
        if call.name == "worktree_apply":
            args = WorktreeApplyArgs.model_validate_json(raw)
            if mode is SandboxMode.READ_ONLY and not args.check_only:
                return "错误：只读模式不能应用 worktree 改动，可先使用 check_only=true"
            try:
                policy = security.build_sandbox_policy(mode=mode, session=session)
                context = replace(
                    registry.context,
                    policy=policy,
                    provider=registry.provider,
                    confine=mode is not SandboxMode.DANGER_FULL_ACCESS,
                )
                data = await apply_worktree_with_policy(
                    store,
                    args.worktree_id,
                    context,
                    check_only=args.check_only,
                    cleanup=args.cleanup,
                    session_id=session.id,
                    verify_command=args.verify_command or post_apply_cmd,
                )
            except WorktreeError as exc:
                conflict_files = (
                    list(exc.data.get("conflicts", [])) if isinstance(exc.data, dict) else []
                )
                session.record_telemetry(
                    "worktree/applied",
                    {
                        "worktree_id": args.worktree_id,
                        "check_only": args.check_only,
                        "ok": False,
                        "conflict": exc.code == ERR_CONFLICT,
                        "conflict_files": conflict_files,
                        **trace_fields(args.worktree_id),
                    },
                )
                raise
            ok = (
                bool(data.get("applicable", True))
                if args.check_only
                else bool(data.get("applied", True))
            )
            conflict_files = (
                list(data.get("conflicts", []))
                if isinstance(data.get("conflicts"), list)
                else []
            )
            session.record_telemetry(
                "worktree/applied",
                {
                    "worktree_id": str(data.get("id", args.worktree_id)),
                    "check_only": args.check_only,
                    "ok": ok,
                    "conflict": bool(conflict_files) or (args.check_only and not ok),
                    "conflict_files": conflict_files,
                    **trace_fields(str(data.get("id", args.worktree_id)), data),
                },
            )
            composition = data.get("composition_check")
            if isinstance(composition, dict) and composition.get("attempted"):
                session.record_telemetry(
                    "worktree/composition_verified",
                    {
                        "worktrees": list(
                            composition.get("worktrees") or [str(data.get("id", ""))]
                        ),
                        "command": " ".join(composition.get("command") or []),
                        "ok": composition.get("status") == "passed",
                        "status": composition.get("status"),
                        "exit_code": composition.get("exit_code"),
                        "duration_ms": composition.get("duration_ms", 0),
                        "report_id": composition.get("report_id"),
                        "checkpoint": composition.get("checkpoint"),
                    },
                )
            return json.dumps(data, ensure_ascii=False, indent=2)
        if call.name == "worktree_rm":
            args = WorktreeRmArgs.model_validate_json(raw)
            if mode is SandboxMode.READ_ONLY:
                return "错误：只读模式不能删除 worktree"
            data = await asyncio.to_thread(
                store.rm,
                args.worktree_id,
                force=args.force,
                keep_branch=args.keep_branch,
            )
            return json.dumps(data, ensure_ascii=False, indent=2)
    except ValidationError as exc:
        return f"错误：{call.name} 的参数不合法：{exc}"
    except WorktreeError as exc:
        return exc.to_tool_message()
    return f"错误：未知 worktree 工具 {call.name}"
