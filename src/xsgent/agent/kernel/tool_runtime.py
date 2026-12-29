"""核心模块：工具执行运行时（ToolRuntime）。

承担 Harness 替模型处理的确定性闭环：
1. 调用前：通过 ``WorkspaceState`` 检查双正交状态（磁盘有效 + 上下文可见），满足时直接短路；
2. 执行时：通过 ``SecurityGate`` 拼装沙箱策略并绑定遥测/后台任务上下文变量；
3. 调用后：记录新读取或按写路径精准失效缓存，并把 ``ToolError`` 与意外异常统一分类为结构化遥测。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Literal

from xsgent.agent.kernel.contracts import ToolResult
from xsgent.agent.kernel.security import SecurityGate
from xsgent.agent.kernel.workspace_state import WorkspaceState
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.telemetry import ReasonCode, ToolExecMeta, ToolStatus, classify_tool_error_text
from xsgent.agent.tools import (
    CURRENT_BG_EXIT,
    CURRENT_TELEMETRY,
    SWARM_BACKGROUND,
    ToolContext,
    ToolError,
)
from xsgent.errors import classify_error

_log = logging.getLogger(__name__)


def normalize_tool_status(tool_name: str, output: str, meta: ToolExecMeta) -> None:
    """统一收口：优先使用执行端已记录事实，文本仅兼容仍返回裸错误文字的旧工具。"""
    if meta.status is ToolStatus.OK:
        if meta.cmd is not None and meta.cmd.timed_out:
            meta.status, meta.reason_code = ToolStatus.TIMEOUT, ReasonCode.COMMAND_TIMEOUT
        elif meta.cmd is not None and (
            (meta.cmd.exit_code is not None and meta.cmd.exit_code != 0)
            or meta.cmd.masked_failure is not None
        ):
            meta.status, meta.reason_code = ToolStatus.FAILED, ReasonCode.NONZERO_EXIT
        elif output.startswith("错误"):
            meta.status, meta.reason_code = classify_tool_error_text(tool_name, output)



def finalize_tool_result(tool_name: str, output: str, meta: ToolExecMeta) -> ToolResult:
    normalize_tool_status(tool_name, output, meta)
    changed = tuple(dict.fromkeys(meta.changed_paths))
    evidence = tuple(dict.fromkeys(
        ref for ref in (
            f"read_dedup:{meta.dedup_source_call_id}" if meta.dedup_source_call_id else None,
            meta.spill_ref,
            (meta.verify_meta or {}).get("evidence_ref"),
        ) if isinstance(ref, str) and ref
    ))
    action: Literal["reread", "retry", "verify", "stop"] | None = None
    if meta.status not in (ToolStatus.OK, ToolStatus.DEDUP_HIT):
        action = "stop"
        # 仅明确发生在本地写入前的校验失败才建议重读/修正参数，不由任意错误正文触发。
        if meta.status is ToolStatus.FAILED and meta.pre_mutation_failure and not changed:
            if meta.reason_code in (
                ReasonCode.FILE_UNREAD_BEFORE_WRITE, ReasonCode.FILE_STALE_MTIME,
            ):
                action = "reread"
            elif meta.reason_code in (
                ReasonCode.EDIT_NOT_FOUND, ReasonCode.EDIT_NOT_UNIQUE, ReasonCode.INVALID_ARGS,
            ):
                action = "retry"
    elif changed:
        action = "verify"
    verify = meta.verify_meta or {}
    return ToolResult(
        status=meta.status, output=output, reason_code=meta.reason_code,
        changed_paths=changed, evidence=evidence,
        recoverable=action in ("reread", "retry"), next_action=action,
        verification_execution=verify.get("execution"),
        verification_coverage=verify.get("coverage"),
        verification_verdict=verify.get("verdict"),
    )


class ToolRuntime:
    """进程内工具执行运行时（普通类，聚焦确定性执行与自愈闭环）。"""

    def __init__(self, *, workspace: WorkspaceState, security: SecurityGate) -> None:
        self._workspace = workspace
        self._security = security

    async def execute_tool_call(
        self,
        call: Any,
        *,
        session: Any,
        mode: SandboxMode,
        executor: Any,
        meta: ToolExecMeta | None = None,
        escalation: Any = None,
        write_grant: Any = None,
        swarm_trunk: bool = False,
        on_bg_exit: Callable[[Any], None] | None = None,
        is_in_context: Callable[[str], bool] | None = None,
    ) -> str:
        """执行单次工具调用，返回回传给模型的文本结果。"""
        execution_meta = meta if meta is not None else ToolExecMeta()
        context_scope = str(session.id)
        policy = self._security.build_sandbox_policy(
            mode=mode,
            session=session,
            write_grant=write_grant,
        )
        # 使用实际执行器的同一 ToolContext 路径边界；无可信上下文时不做缓存短路。
        registry_context = getattr(executor, "context", None)
        read_context = (
            replace(registry_context, policy=policy,
                    confine=policy.mode is not SandboxMode.DANGER_FULL_ACCESS)
            if isinstance(registry_context, ToolContext) else None
        )
        read_req_stamp = (
            self._workspace.resolve_read_call(call.name, call.arguments, context=read_context)
            if (escalation is None and write_grant is None and read_context is not None)
            else None
        )
        if read_req_stamp is not None and is_in_context is not None:
            vis = self._workspace.inspect_read_visibility(
                read_req_stamp[0],
                read_req_stamp[1],
                is_in_context=is_in_context,
                context_scope=context_scope,
            )
            if vis.can_short_circuit and vis.call_id is not None:
                raw_path = ""
                try:
                    raw_path = str(json.loads(call.arguments or "{}").get("path") or "")
                except Exception:
                    raw_path = ""
                execution_meta.status = ToolStatus.DEDUP_HIT
                execution_meta.reason_code = ReasonCode.READ_DEDUP_HIT
                execution_meta.dedup_hit = True
                execution_meta.dedup_source_call_id = vis.call_id
                if raw_path:
                    execution_meta.add_target_path(raw_path)
                scope_note = (
                    "请求行范围已被先前读取覆盖"
                    if vis.is_subrange
                    else "与先前读取结果完全相同"
                )
                return (
                    f"（未重复读取）{raw_path} "
                    f"自上次读取后没有变化，{scope_note}（调用 {vis.call_id}），"
                    "内容仍在上下文中，直接引用即可。"
                )

        tok_swarm = SWARM_BACKGROUND.set(swarm_trunk)
        tok_meta = CURRENT_TELEMETRY.set(execution_meta)
        tok_bg = CURRENT_BG_EXIT.set(on_bg_exit if call.name == "run_command" else None)
        try:
            result = await executor.execute(
                call.name,
                call.arguments,
                policy=policy,
            )
            result = str(result)
            normalize_tool_status(call.name, result, execution_meta)
            if (
                read_req_stamp is not None
                and execution_meta.status is ToolStatus.OK
                and not result.startswith("错误")
            ):
                req, stamp = read_req_stamp
                delivered = execution_meta.read_meta or {}
                # 没有实际交付元数据、行内截断、读取期间文件变动时，不授予缓存命中。
                if (
                    delivered.get("complete_lines") is True
                    and delivered.get("range_start") == req.offset
                    and delivered.get("file_version") == f"{stamp.mtime_ns}:{stamp.size}"
                    and isinstance(delivered.get("range_end"), int)
                    and isinstance(delivered.get("total_lines"), int)
                    and self._workspace.resolve_read_call(
                        call.name, call.arguments, context=read_context
                    ) == (req, stamp)
                ):
                    self._workspace.record_read_cache(
                        req, stamp, call.id,
                        range_end=delivered["range_end"], total_lines=delivered["total_lines"],
                        context_scope=context_scope,
                    )
            return str(result)
        except ToolError as exc:
            msg = f"错误：{exc}"
            if execution_meta.status is ToolStatus.OK:
                execution_meta.status, execution_meta.reason_code = classify_tool_error_text(
                    call.name, msg
                )
                execution_meta.error_kind = classify_error(exc).value
            return msg
        except Exception as exc:
            _log.exception("工具 %s 执行时出现异常", call.name)
            execution_meta.status = ToolStatus.FAILED
            execution_meta.reason_code = ReasonCode.TOOL_EXCEPTION
            execution_meta.error_kind = classify_error(exc).value
            return f"错误：工具执行时出现异常（{type(exc).__name__}）：{exc}"
        finally:
            # Committed effects may precede an error or cancellation. Invalidate on
            # actual mutation facts as well as unknown named write outcomes.
            try:
                if execution_meta.changed_paths:
                    self._workspace.invalidate_paths(execution_meta.changed_paths)
                elif call.name in ("write_file", "edit_file", "multi_edit"):
                    self._workspace.invalidate_for_write_args(call.arguments)
            finally:
                CURRENT_TELEMETRY.reset(tok_meta)
                CURRENT_BG_EXIT.reset(tok_bg)
                SWARM_BACKGROUND.reset(tok_swarm)


    async def execute_tool_call_structured(
        self,
        call: Any,
        *,
        session: Any,
        mode: SandboxMode,
        executor: Any,
        meta: ToolExecMeta | None = None,
        escalation: Any = None,
        write_grant: Any = None,
        swarm_trunk: bool = False,
        on_bg_exit: Callable[[Any], None] | None = None,
        is_in_context: Callable[[str], bool] | None = None,
    ) -> ToolResult:
        """并发安全的直接入口；结果随调用返回，不存任何跨调用 last_result。"""
        execution_meta = meta if meta is not None else ToolExecMeta()
        result = await self.execute_tool_call(
            call, session=session, mode=mode, executor=executor,
            meta=execution_meta, escalation=escalation, write_grant=write_grant,
            swarm_trunk=swarm_trunk, on_bg_exit=on_bg_exit, is_in_context=is_in_context,
        )
        return finalize_tool_result(call.name, result, execution_meta)
