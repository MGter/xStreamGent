"""阶段 4「按数据扩展」第二部分工具入口：变异/性质测试、推测执行、记录回放、rerere 与度量。

- ``mutation_test`` / ``property_test``：隔离副本变异测试与基于性质的边界输入检查；
- ``speculate_hypotheses``：同一 base_commit 的隔离并行假设比较；
- ``record_replay``：脱敏录制响应序列并按请求指纹回放（可注入故障序列）；
- ``git_rerere_reuse``：在隔离 worktree 中尝试复用 rerere 冲突解决记录；
- ``metrics_report``：按三组样本计算错误放行/单位成功成本/交付时间/重复工作/维护成本。

全部工具只表达语义，失败以结构化 JSON（``ok=False`` + 错误码/建议）返回，不抛异常击穿模型循环。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from xsgent.agent.toolchain.metrics import compute_metrics_report
from xsgent.agent.toolchain.mutation import (
    CommandPropertyTester,
    MutationError,
    MutationRequest,
    MutationTester,
    PropertyRequest,
)
from xsgent.agent.toolchain.record_replay import (
    FaultSpec,
    Recorder,
    Recording,
    RecordingError,
    Replayer,
    parse_request,
    parse_response,
)
from xsgent.agent.toolchain.rerere import RerereError, RerereManager
from xsgent.agent.toolchain.speculate import (
    SpeculateError,
    SpeculationRequest,
    SpeculationRunner,
)
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry


def _dump(payload: dict[str, Any]) -> str:
    """把结构化结果序列化为模型可读的 JSON 文本。"""
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _error_payload(code: str, message: str, next_action: str | None = None) -> str:
    payload: dict[str, Any] = {
        "ok": False,
        "error": {"code": code, "message": message},
        "next_action": next_action,
    }
    return _dump(payload)


class RecordReplayArgs(BaseModel):
    """``record_replay`` 参数：录制响应样本或回放已保存的录制。"""

    mode: Literal["record", "replay"] = Field(
        default="replay", description="record=脱敏保存响应样本；replay=按请求指纹回放录制。"
    )
    recording_path: str = Field(
        description="工作区内相对 JSON 路径，例如 .xsgent/recordings/orders.json。"
    )
    requests: list[dict[str, Any]] = Field(
        default_factory=list,
        description="请求列表：{method, url, headers, body}；replay 模式省略时按录制请求序列回放。",
    )
    responses: list[dict[str, Any]] = Field(
        default_factory=list,
        description="record 模式的响应样本：{status_code, headers, body}，与 requests 一一对应。",
    )
    environment: dict[str, Any] = Field(
        default_factory=dict,
        description="环境标识（如 service_version/python/os），敏感键自动脱敏。",
    )
    faults: list[str | dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "replay 模式按序注入的故障序列：ok/timeout/server_error/disconnect/out_of_order，"
            "或 {kind, status_code, detail}。"
        ),
    )
    recording_id: str | None = Field(default=None, description="record 模式可选录制 id。")


class GitRerereReuseArgs(BaseModel):
    """``git_rerere_reuse`` 参数：在隔离 worktree 中合并并尝试复用 rerere 记录。"""

    into: str = Field(default="HEAD", description="合并目标提交/引用（默认当前 HEAD）。")
    incoming: str = Field(description="要合入的提交/引用。")


class MetricsReportArgs(BaseModel):
    """``metrics_report`` 参数：三组任务尝试样本与维护投入。"""

    samples: list[dict[str, Any]] = Field(
        min_length=1,
        description=(
            "尝试样本列表：{task_id, group(control/adapted/collaborative), system_passed, "
            "acceptance_passed, duration_seconds, timed_out?, tokens?, cost?, duplicate_work?, "
            "parse_failed?, raw_command_fallback?}。"
        ),
    )
    maintenance: list[dict[str, Any]] = Field(
        default_factory=list,
        description="维护投入列表：{group, adapter_fix_hours, notes?}。",
    )
    thresholds: dict[str, Any] | None = Field(
        default=None,
        description="可选阈值：{max_false_release_count, max_maintenance_hours, "
        "min_improvement_pct, high_percentile}。",
    )


_MUTATION_TEST_DESCRIPTION = (
    "变异测试：对工作区内目标 Python 源文件做确定性 AST 变异（比较运算替换、布尔取反、"
    "条件取反、边界常量±1），在隔离临时副本中逐个运行指定测试/检查（argv 或 command），"
    "返回被测试杀死的变异体数量、存活变异体与位置（源码行/列/原始与变异表达式）、错误数"
    "与预算。存活不等于等价变异，请模型识别等价变异并补充真正缺少的断言；不修改真实工作区。"
)

_PROPERTY_TEST_DESCRIPTION = (
    "基于性质的测试：用确定性边界输入生成器（numeric/string/collection/time，固定 seed）"
    "或显式输入列表，经 argv/command（{input} 占位符）检查性质：exit_zero（退出码均为 0）、"
    "idempotent（两次运行输出一致）或 output_contains（输出均包含 pattern）。"
    "失败时保存反例（输入+输出+证据引用）；反例不等于已确认缺陷，请结合需求判断。"
)

_SPECULATE_HYPOTHESES_DESCRIPTION = (
    "推测执行：对多个候选假设从同一 base_commit 在各自独立临时 git worktree 中并行运行，"
    "统一验收条件（acceptance 指纹一致），限制并发数、步数、token 与总耗时预算。"
    "返回每个假设的结果与证据、预算消耗以及按统一口径能否区分各假设（唯一胜出/并列/全部失败/"
    "不确定/预算耗尽）。不会合并或修改共享主线，也不会扩大任何授权；是否采纳由模型/用户决定。"
)

_RECORD_REPLAY_DESCRIPTION = (
    "记录与回放外部服务响应：record 模式用 output_filter.redact 与敏感 header 名单脱敏后原子保存"
    "响应序列、环境标识与请求指纹；replay 模式按同一请求序列校验指纹并重放，支持按序注入"
    "ok/timeout/server_error(5xx)/disconnect/out_of_order 故障序列，并提示录制环境/实时响应的差异。"
    "请求指纹不匹配或序列长度不一致会明确报错；差异的业务含义留给模型判断。"
)

_GIT_RERERE_REUSE_DESCRIPTION = (
    "Git rerere 复用：在隔离临时 worktree 中把 incoming 合并到 into，启用 rerere.enabled 并检测"
    "哪些冲突已被 rr-cache 自动套用历史解决方式，返回复用路径、解决内容预览、rr-cache 条目数与"
    "git rerere status/diff 证据。rerere 不支持或状态异常会明确报错；复用仅代表历史选择被套用，"
    "旧选择是否仍符合当前语义必须由模型/用户确认。不修改主工作区。"
)

_METRICS_REPORT_DESCRIPTION = (
    "度量「减轻模型负担」：对照三组样本（control 对照=通用命令原始输出；adapted 适配=语义入口+"
    "分层摘要；collaborative 协作=适配+契约+隔离+合并队列）计算错误放行次数与占比、单位成功成本"
    "（成功数为 0 时单列失败且不计算）、交付时间中位数/p90 与超时率、重复工作计数、维护成本"
    "（修复工时/解析失败率/通用命令回退率），输出结构化报告、对照说明与阈值提示。"
)


async def _mutation_test_handler(args: MutationRequest, context: ToolContext) -> str:
    try:
        tester = MutationTester(Path(context.root), context=context)
        report = await tester.run(args, context=context)
    except MutationError as exc:
        return _dump(exc.to_dict())
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


async def _property_test_handler(args: PropertyRequest, context: ToolContext) -> str:
    try:
        tester = CommandPropertyTester(Path(context.root), context=context)
        report = await tester.run(args, context=context)
    except MutationError as exc:
        return _dump(exc.to_dict())
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


async def _speculate_hypotheses_handler(args: SpeculationRequest, context: ToolContext) -> str:
    try:
        runner = SpeculationRunner(Path(context.root), context=context)
        report = await runner.run(args, context=context)
    except SpeculateError as exc:
        return _dump(exc.to_dict())
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


def _resolve_recording_path(context: ToolContext, raw: str) -> Path:
    root = Path(context.root).resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise RecordingError(
            "RECORD_INVALID",
            f"录制路径必须在工作区内：{raw!r}",
            next_action="提供工作区内相对路径，例如 .xsgent/recordings/demo.json",
        ) from exc
    return resolved


async def _record_replay_handler(args: RecordReplayArgs, context: ToolContext) -> str:
    try:
        path = _resolve_recording_path(context, args.recording_path)
        if args.mode == "record":
            if not args.requests:
                return _error_payload(
                    "RECORD_INVALID", "record 模式需要非空 requests", "提供请求与对应响应样本"
                )
            requests = [parse_request(item) for item in args.requests]
            responses = [parse_response(item) for item in args.responses]
            recorder = Recorder(
                environment=args.environment or None, recording_id=args.recording_id
            )
            recording = recorder.build(requests, responses)
            path.parent.mkdir(parents=True, exist_ok=True)
            recording.save(path)
            rel = path.relative_to(Path(context.root).resolve()).as_posix()
            return _dump(
                {
                    "ok": True,
                    "mode": "record",
                    "path": rel,
                    "recording_id": recording.recording_id,
                    "exchanges": len(recording.exchanges),
                    "environment": recording.environment,
                }
            )
        recording = Recording.load(path)
        requests = [parse_request(item) for item in args.requests] if args.requests else None
        faults: list[FaultSpec] = []
        for item in args.faults:
            if isinstance(item, str):
                try:
                    faults.append(FaultSpec.model_validate({"kind": item}))
                except ValidationError as exc:
                    raise RecordingError(
                        "RECORD_INVALID",
                        f"不支持的故障类型：{item!r}",
                        next_action="使用 ok/timeout/server_error/disconnect/out_of_order",
                    ) from exc
            else:
                faults.append(FaultSpec.model_validate(item))
        replayer = Replayer(recording)
        report = await replayer.replay(
            requests,
            faults=faults,
            environment=args.environment or None,
        )
    except RecordingError as exc:
        return _dump(exc.to_dict())
    except ValidationError as exc:
        return _error_payload(
            "RECORD_INVALID", f"回放参数不合法：{exc}", "检查 faults/requests 格式"
        )
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


async def _git_rerere_reuse_handler(args: GitRerereReuseArgs, context: ToolContext) -> str:
    try:
        manager = RerereManager(Path(context.root))
        report = manager.reuse_merge(args.into, args.incoming)
    except RerereError as exc:
        return _dump(exc.to_dict())
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


async def _metrics_report_handler(args: MetricsReportArgs, context: ToolContext) -> str:
    del context
    try:
        report = compute_metrics_report(
            args.samples,
            maintenance=args.maintenance,
            thresholds=args.thresholds,
        )
    except ValidationError as exc:
        return _error_payload(
            "METRICS_INVALID",
            f"样本/阈值参数不合法：{exc}",
            "检查 samples 与 maintenance 字段是否符合模型定义",
        )
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


def register_analysis_tools(registry: ToolRegistry) -> None:
    """注册阶段 4 第二部分分析与度量工具。"""
    registry.register(
        Tool(
            name="mutation_test",
            description=_MUTATION_TEST_DESCRIPTION,
            args_model=MutationRequest,
            handler=_mutation_test_handler,
        )
    )
    registry.register(
        Tool(
            name="property_test",
            description=_PROPERTY_TEST_DESCRIPTION,
            args_model=PropertyRequest,
            handler=_property_test_handler,
        )
    )
    registry.register(
        Tool(
            name="speculate_hypotheses",
            description=_SPECULATE_HYPOTHESES_DESCRIPTION,
            args_model=SpeculationRequest,
            handler=_speculate_hypotheses_handler,
        )
    )
    registry.register(
        Tool(
            name="record_replay",
            description=_RECORD_REPLAY_DESCRIPTION,
            args_model=RecordReplayArgs,
            handler=_record_replay_handler,
        )
    )
    registry.register(
        Tool(
            name="git_rerere_reuse",
            description=_GIT_RERERE_REUSE_DESCRIPTION,
            args_model=GitRerereReuseArgs,
            handler=_git_rerere_reuse_handler,
        )
    )
    registry.register(
        Tool(
            name="metrics_report",
            description=_METRICS_REPORT_DESCRIPTION,
            args_model=MetricsReportArgs,
            handler=_metrics_report_handler,
        )
    )
