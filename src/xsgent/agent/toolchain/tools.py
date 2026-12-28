"""注册 ``diagnose`` 与 ``verify`` 两个语义化工具。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from xsgent.agent.telemetry import ReasonCode, ToolStatus
from xsgent.agent.toolchain.contract import ExecutionResult, ExecutionState, render_execution_result
from xsgent.agent.toolchain.facade import (
    DEFAULT_MAX_ISSUES,
    DiagnoseRequest,
    VerifyRequest,
    run_diagnose,
    run_verify,
)
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry


class DiagnoseArgs(BaseModel):
    """``diagnose`` 参数：只描述语义，不拼命令。"""

    targets: list[str] | None = Field(
        default=None,
        description="可选：显式指定要诊断的文件或目录（相对工作区）；省略时优先用 git 改动文件。",
    )
    adapters: list[str] | None = Field(
        default=None,
        description=("可选：限定适配器（按项目语言自动探测，省略时不强行运行未配置工具）。"),
    )
    all: bool = Field(
        default=False,
        description=(
            "为 true 时对整个项目运行 lint（范围变为 project）；"
            "默认 ruff 检查改动文件、pyright 项目级检查。"
        ),
    )
    detail: Literal["brief", "summary", "full"] = Field(
        default="summary",
        description=(
            "渐进披露层级：brief=结论/缺失检查/关键数量；summary=默认，附新增已解决、"
            "代表性失败与证据引用；full=附完整结构化契约 JSON（原始输出仍用 result_read）。"
        ),
    )
    max_issues: int = Field(
        default=DEFAULT_MAX_ISSUES,
        ge=1,
        le=200,
        description="展示的问题条目上限；超出计入 omitted，完整记录保存在 evidence_ref。",
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        le=600.0,
        description="可选：单次检查命令超时秒数（默认 120 秒）；超时会明示未完成，不会当作通过。",
    )


class VerifyArgs(BaseModel):
    """``verify`` 参数：确定必跑检查并归集失败样例。"""

    targets: list[str] | None = Field(
        default=None,
        description="可选：显式指定测试目标（相对工作区）；省略时运行项目级测试。",
    )
    checks: list[str] | None = Field(
        default=None,
        description=(
            "可选：限定要运行的检查适配器；省略时仅运行当前项目已配置的多语言检查"
            "（不适用于无配置的构建系统，此时请直接用 run_command 执行构建/测试命令）。"
        ),
    )
    detail: Literal["brief", "summary", "full"] = Field(
        default="summary",
        description=(
            "渐进披露层级：brief=结论/缺失检查/关键数量；summary=默认摘要；"
            "full=附完整结构化契约 JSON。"
        ),
    )
    max_issues: int = Field(
        default=DEFAULT_MAX_ISSUES,
        ge=1,
        le=200,
        description="展示的问题/失败用例上限；超出计入 omitted，完整记录保存在 evidence_ref。",
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        le=600.0,
        description="可选：单次检查命令超时秒数（默认 120 秒）；超时会明示未完成，不会当作通过。",
    )


_DIAGNOSE_DESCRIPTION = (
    "语义化诊断入口（execution-result-v2 契约）：识别 git 改动文件（含未跟踪），按项目配置探测 "
    "对应语言适配器（如 ruff/pyright、clang_tidy、eslint/tsc、go_vet、cargo_clippy 等），"
    "在受控执行层按当前权限/沙箱策略与超时运行检查并解析结构化诊断。"
    "执行状态 execution、覆盖 coverage、业务结论 verdict 与展示条数相互独立：超时、必需工具缺失、"
    "输出不可解析或被拒绝都绝不会返回 clean，判决为 unknown 并给出恢复建议与证据引用。"
    "默认优先展示改动文件的问题，但项目级类型检查覆盖全项目，未改动文件中的新错误仍计入总数并展示；"
    "支持基线比对（新增/已解决/未变，行号漂移不误判），不可比时增量留空。"
    "完整记录与原始输出留底为 evidence_ref（如 out-17），可用 result_read / result_search 回读。"
    "只读运行，不触发审批。"
)

_VERIFY_DESCRIPTION = (
    "语义化验证入口（execution-result-v2 契约）：按当前项目配置探测对应语言检查"
    "（如 Python/JS/Go/Rust/C++ 适配器或自定义配置；若项目仅使用 make 等自定义构建，"
    "请直接用 run_command 执行构建/测试），在受控执行层按当前权限/沙箱策略与超时执行"
    "并归集失败样例；测试失败条目保留规则、用例、产物等领域字段。"
    "坚持 execution/coverage/verdict 独立：测试进程退出码为 0 但输出明确报告失败时"
    "标记状态不一致并保留失败用例；超时或缺失工具时明示未完成，绝不当作通过。"
    "同样支持基线变化、渐进披露（brief/summary/full）与 evidence_ref 留底回读。"
    "只读运行，不触发审批。"
)


def _record_verify_telemetry(result: ExecutionResult, context: ToolContext) -> None:
    """将领域验证结果（ExecutionResult）同步写入 ToolExecMeta，供 ToolRuntime 派生结构化事实。"""
    meta = context.telemetry
    if meta is None:
        return
    meta.verify_meta = {
        "kind": result.kind,
        "execution": result.execution.value,
        "coverage": result.coverage.value,
        "verdict": result.verdict.value,
        "evidence_ref": result.evidence_ref,
        "issue_count": len(result.issues),
        "inconsistent": bool(result.inconsistent),
        "checked": list(result.checked),
        "incomplete_checks": [c.name for c in result.incomplete_checks()],
    }
    # evidence_ref 是验证证据，不伪装成长命令 spill_ref。
    if result.execution is ExecutionState.TIMEOUT:
        meta.status = ToolStatus.TIMEOUT
        meta.reason_code = ReasonCode.COMMAND_TIMEOUT
    elif result.execution is ExecutionState.ERROR:
        if any(check.error_kind == "denied" for check in result.checks):
            meta.status = ToolStatus.DENIED
            meta.reason_code = ReasonCode.SANDBOX_DENIED
        else:
            meta.status = ToolStatus.FAILED
            meta.reason_code = ReasonCode.TOOL_EXCEPTION


async def _diagnose_handler(args: DiagnoseArgs, context: ToolContext) -> str:
    request = DiagnoseRequest(
        targets=args.targets,
        adapters=args.adapters,
        all=args.all,
        detail=args.detail,
        max_issues=args.max_issues,
        timeout_seconds=args.timeout_seconds,
    )
    result = await run_diagnose(request, context)
    _record_verify_telemetry(result, context)
    return render_execution_result(result, detail=args.detail)


async def _verify_handler(args: VerifyArgs, context: ToolContext) -> str:
    request = VerifyRequest(
        targets=args.targets,
        checks=args.checks,
        detail=args.detail,
        max_issues=args.max_issues,
        timeout_seconds=args.timeout_seconds,
    )
    result = await run_verify(request, context)
    _record_verify_telemetry(result, context)
    return render_execution_result(result, detail=args.detail)


def register_toolchain_tools(registry: ToolRegistry) -> None:
    """把 diagnose / verify 注册到工具表。"""
    registry.register(
        Tool(
            name="diagnose",
            description=_DIAGNOSE_DESCRIPTION,
            args_model=DiagnoseArgs,
            handler=_diagnose_handler,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="verify",
            description=_VERIFY_DESCRIPTION,
            args_model=VerifyArgs,
            handler=_verify_handler,
            read_only=True,
        )
    )
