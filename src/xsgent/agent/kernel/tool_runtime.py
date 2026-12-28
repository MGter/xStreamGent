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
from typing import Any

from xsgent.agent.kernel.security import SecurityGate
from xsgent.agent.kernel.workspace_state import WorkspaceState
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.telemetry import ReasonCode, ToolExecMeta, ToolStatus, classify_tool_error_text
from xsgent.agent.tools import CURRENT_BG_EXIT, CURRENT_TELEMETRY, SWARM_BACKGROUND, ToolError
from xsgent.errors import classify_error

_log = logging.getLogger(__name__)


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
        read_req_stamp = (
            self._workspace.resolve_read_call(call.name, call.arguments)
            if (escalation is None and write_grant is None)
            else None
        )
        if read_req_stamp is not None and is_in_context is not None:
            vis = self._workspace.inspect_read_visibility(
                read_req_stamp[0],
                read_req_stamp[1],
                is_in_context=is_in_context,
            )
            if vis.can_short_circuit and vis.call_id is not None:
                raw_path = ""
                try:
                    raw_path = str(json.loads(call.arguments or "{}").get("path") or "")
                except Exception:
                    raw_path = ""
                if meta is not None:
                    meta.status = ToolStatus.DEDUP_HIT
                    meta.reason_code = ReasonCode.READ_DEDUP_HIT
                    meta.dedup_hit = True
                    if raw_path:
                        meta.add_target_path(raw_path)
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
        execution_meta = meta if meta is not None else ToolExecMeta()
        tok_meta = CURRENT_TELEMETRY.set(execution_meta)
        tok_bg = CURRENT_BG_EXIT.set(on_bg_exit if call.name == "run_command" else None)
        try:
            policy = self._security.build_sandbox_policy(
                mode=mode,
                session=session,
                write_grant=write_grant,
            )
            result = await executor.execute(
                call.name,
                call.arguments,
                policy=policy,
            )
            if read_req_stamp is not None and not result.startswith("错误"):
                req, stamp = read_req_stamp
                delivered = execution_meta.read_meta or {}
                # 没有实际交付元数据、行内截断、读取期间文件变动时，不授予缓存命中。
                if (
                    delivered.get("complete_lines") is True
                    and delivered.get("range_start") == req.offset
                    and delivered.get("file_version") == f"{stamp.mtime_ns}:{stamp.size}"
                    and isinstance(delivered.get("range_end"), int)
                    and isinstance(delivered.get("total_lines"), int)
                    and self._workspace.resolve_read_call(call.name, call.arguments) == (req, stamp)
                ):
                    self._workspace.record_read_cache(
                        req, stamp, call.id,
                        range_end=delivered["range_end"], total_lines=delivered["total_lines"],
                    )
            elif call.name in ("write_file", "edit_file", "multi_edit"):
                self._workspace.invalidate_for_write_args(call.arguments)
            return str(result)
        except ToolError as exc:
            msg = f"错误：{exc}"
            if meta is not None and meta.status is ToolStatus.OK:
                meta.status, meta.reason_code = classify_tool_error_text(call.name, msg)
                meta.error_kind = classify_error(exc).value
            return msg
        except Exception as exc:
            _log.exception("工具 %s 执行时出现异常", call.name)
            if meta is not None:
                meta.status = ToolStatus.FAILED
                meta.reason_code = ReasonCode.TOOL_EXCEPTION
                meta.error_kind = classify_error(exc).value
            return f"错误：工具执行时出现异常（{type(exc).__name__}）：{exc}"
        finally:
            CURRENT_TELEMETRY.reset(tok_meta)
            CURRENT_BG_EXIT.reset(tok_bg)
            SWARM_BACKGROUND.reset(tok_swarm)
