"""阶段 2 工具入口：任务契约校验/并行分组与本地合并队列（设计 0024 §4.2–§4.4）。

工具命名与阶段 1 一致，只表达语义（任务契约、候选提交、验收条目），不拼接 git 命令：

- ``task_contract_plan``：校验任务契约、检测依赖环并输出并行分组（只读）；
- ``merge_queue_submit``：把任务候选连同契约登记到本地合并队列；
- ``merge_queue_process``：执行一轮隔离组合验收（默认调用阶段 1 ``verify``）；
- ``merge_queue_status``：查询队列状态、等待列表与轮次表（只读）；
- ``merge_queue_deliver``：交付前核对目标 HEAD 与已验证候选起点，输出补丁、报告与剩余风险。

队列状态持久化在 ``.xsgent/merge-queue.json``，git 操作全部经由公共执行层 ``Repo``，
验收工具上下文沿用调用方权限模式与沙箱后端。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from threading import Event
from typing import Any, Literal

from pydantic import BaseModel, Field

from xsgent.agent.toolchain.lease import LeaseError, TaskLeaseManager
from xsgent.agent.toolchain.merge_queue import (
    MergeQueue,
    MergeQueueError,
    QueueRound,
    ToolchainAcceptanceRunner,
    render_rounds_table,
)
from xsgent.agent.toolchain.task_contract import (
    TaskContractError,
    build_task_graph,
    parse_task_contract,
)
from xsgent.agent.toolchain.worker import await_settled_worker, run_thread_settled
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry

DetailLevel = Literal["brief", "summary", "full"]


def _dump(payload: dict[str, Any]) -> str:
    """把结构化结果序列化为模型可读的 JSON 文本。"""
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _error(exc: TaskContractError | MergeQueueError | LeaseError) -> str:
    """把阶段 2/3 错误转换为结构化工具输出。"""
    return _dump(exc.to_dict())


class TaskContractPlanArgs(BaseModel):
    """``task_contract_plan`` 参数：一组待校验的任务契约。"""

    contracts: list[dict[str, Any]] = Field(
        min_length=1,
        description=(
            "任务契约对象列表，字段见设计 0024 §4.2："
            "task_id / goal / base_commit / contract / depends_on / critical_inputs / "
            "write_scope / acceptance / deliverables。"
        ),
    )
    allow_missing_dependencies: bool = Field(
        default=False,
        description="为 true 时允许依赖的其它任务尚未登记，只把缺失依赖单列而不报错。",
    )


class MergeQueueSubmitArgs(BaseModel):
    """``merge_queue_submit`` 参数：登记单个任务候选。"""

    contract: dict[str, Any] = Field(
        description="任务契约对象（task_id / goal / base_commit / contract / depends_on 等）。",
    )
    candidate_commit: str = Field(
        description="候选提交哈希或引用（如 worktree 分支名）；必须是仓库内可达提交。",
    )
    target_ref: str = Field(
        default="HEAD",
        description="目标分支或引用（首次初始化队列时生效，如 main 或 HEAD）。",
    )
    worktree_id: str | None = Field(
        default=None,
        description="可选：候选来自哪个隔离 worktree，仅用于记录溯源。",
    )
    lease_id: str | None = Field(
        default=None,
        description="可选：提交候选时的任务租约 id；提供时会校验租约代次与过期。",
    )
    holder: str | None = Field(
        default=None,
        description="可选：租约持有者标识（提供租约凭据时必填）。",
    )
    epoch: int | None = Field(
        default=None,
        ge=1,
        description="可选：租约代次；旧代次或已过期的新写入会被拒收。",
    )


class MergeQueueProcessArgs(BaseModel):
    """``merge_queue_process`` 参数：执行一轮候选组合验收。"""

    target_ref: str = Field(
        default="HEAD",
        description="目标分支或引用（首次初始化队列时生效，如 main 或 HEAD）。",
    )
    retry_failed: bool = Field(
        default=False,
        description="为 true 时把上次失败的候选重新置为待验收（修复后重跑）。",
    )
    acceptance_map: dict[str, list[str]] | None = Field(
        default=None,
        description=(
            "可选：把契约验收条目映射到具体测试目标，"
            '例如 {"C2": ["tests/test_e2e.py::test_c2_timeout"]}。'
        ),
    )
    targets: list[str] | None = Field(
        default=None,
        description="可选：显式指定集成验证的测试目标；省略时按 acceptance_map 或项目配置。",
    )
    checks: list[str] | None = Field(
        default=None,
        description="可选：限定要运行的检查（如 ['ruff', 'pyright', 'pytest']）。",
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        le=600.0,
        description="可选：单次检查命令超时秒数；超时会明示未完成，绝不当作通过。",
    )
    max_issues: int = Field(
        default=20,
        ge=1,
        le=200,
        description="失败样例展示上限；失败时仍保留最小失败用例与真实输出。",
    )
    detail: DetailLevel = Field(
        default="summary",
        description=(
            "渐进披露层级：brief=轮次表、候选与调度动作；summary=附失败样例与最小复现；"
            "full=附完整结构化契约与检查明细。"
        ),
    )


class MergeQueueStatusArgs(BaseModel):
    """``merge_queue_status`` 参数：查询合并队列状态。"""

    detail: DetailLevel = Field(
        default="summary",
        description="brief=仅状态与轮次表；summary=附候选与失败摘要；full=附完整历史轮次。",
    )


class MergeQueueDeliverArgs(BaseModel):
    """``merge_queue_deliver`` 参数：交付前一致性核对与交付物生成。"""

    target_ref: str = Field(
        default="HEAD",
        description="目标分支或引用（首次初始化队列时生效，如 main 或 HEAD）。",
    )
    merge_permission: bool = Field(
        default=False,
        description=(
            "为 true 且目标为当前干净检出分支时才尝试快进合并；"
            "默认 false：只交付补丁、测试报告与剩余风险，不修改目标分支、不 push。"
        ),
    )
    task_ids: list[str] | None = Field(
        default=None,
        description="可选：只交付指定任务（自动带上依赖闭包）；省略时交付全部 passed 候选。",
    )
    include_patch: bool = Field(
        default=True,
        description="为 true 时在结果中附带完整 unified diff 补丁；为 false 时只给出长度。",
    )
    detail: DetailLevel = Field(
        default="summary",
        description="brief=结论与剩余风险；summary=附测试报告摘要；full=附完整测试报告。",
    )


_TERMINAL_REF_HINT = "未修改目标分支、未 push"


def _round_payload(item: QueueRound, detail: DetailLevel) -> dict[str, Any]:
    """按披露层级导出单轮记录。"""
    if detail == "full":
        return item.model_dump(mode="json")
    payload: dict[str, Any] = {
        "round": item.round,
        "target_head": item.target_head,
        "previous_target_head": item.previous_target_head,
        "rebuilt_on_new_target": item.rebuilt_on_new_target,
        "candidates": [candidate.model_dump(mode="json") for candidate in item.candidates],
        "combo_commit": item.combo_commit,
        "verified_ref": item.verified_ref,
        "acceptance_items": list(item.acceptance_items),
        "passed": item.passed,
        "verdict": item.verdict,
        "execution": item.execution,
        "coverage": item.coverage,
        "actual_observation": item.actual_observation,
        "scheduler_action": item.scheduler_action,
        "conflicts": list(item.conflicts),
        "observed_at": item.observed_at,
    }
    if detail == "summary":
        if item.failure is not None:
            payload["failure"] = item.failure.model_dump(mode="json")
        if item.reproduction is not None:
            payload["reproduction"] = item.reproduction.model_dump(mode="json")
        payload["checks"] = list(item.checks)
    else:
        if item.reproduction is not None:
            payload["reproduction"] = {
                "task_id": item.reproduction.task_id,
                "addressed_to": list(item.reproduction.addressed_to),
                "failing_test": item.reproduction.failing_test,
                "repro_command": item.reproduction.repro_command,
                "candidate_ids": dict(item.reproduction.candidate_ids),
            }
    return payload


def _contract_snapshot(queue: MergeQueue, detail: DetailLevel) -> dict[str, Any]:
    """队列摘要里按披露层级裁剪候选字段。"""
    summary = queue.summary()
    candidates = summary["candidates"]
    if detail == "brief":
        candidates = {
            tid: {
                "task_id": tid,
                "state": info["state"],
                "candidate_commit": info["candidate_commit"],
                "waiting_for": info["waiting_for"],
                "blocking_reason": info["blocking_reason"],
            }
            for tid, info in candidates.items()
        }
    elif detail == "summary":
        for info in candidates.values():
            failure = info.get("failure")
            if isinstance(failure, dict):
                failure.pop("observed_output", None)
    summary["candidates"] = candidates
    return summary


async def _task_contract_plan_handler(args: TaskContractPlanArgs, context: ToolContext) -> str:
    del context
    try:
        contracts = [parse_task_contract(item) for item in args.contracts]
        graph = build_task_graph(
            contracts, allow_missing_dependencies=args.allow_missing_dependencies
        )
    except TaskContractError as exc:
        return _error(exc)
    return _dump(
        {
            "ok": True,
            "count": len(contracts),
            "order": list(graph.order),
            "groups": [list(group) for group in graph.groups],
            "missing_dependencies": {
                key: list(value) for key, value in graph.missing_dependencies.items()
            },
            "contracts": [contract.to_dict() for contract in contracts],
        }
    )


async def _merge_queue_submit_handler(args: MergeQueueSubmitArgs, context: ToolContext) -> str:
    def _run_sync() -> tuple[Any, dict[str, Any]]:
        contract = parse_task_contract(args.contract)
        lease_fields = (args.lease_id, args.holder, args.epoch)
        if any(value is not None for value in lease_fields):
            if args.lease_id is None or args.holder is None or args.epoch is None:
                raise LeaseError(
                    "LEASE_INVALID",
                    "提供租约凭据时必须同时给出 lease_id / holder / epoch",
                    next_action="补齐租约凭据后重新提交候选",
                )
            TaskLeaseManager(Path(context.root)).validate(
                contract.task_id, args.lease_id, args.holder, args.epoch
            )
        queue = MergeQueue(Path(context.root), target_ref=args.target_ref)
        candidate = queue.enqueue(contract, args.candidate_commit, worktree_id=args.worktree_id)
        return candidate, queue.summary()

    try:
        candidate, summary = await run_thread_settled(_run_sync)
    except (TaskContractError, MergeQueueError, LeaseError) as exc:
        return _error(exc)
    return _dump(
        {
            "ok": True,
            "task_id": candidate.task_id,
            "state": candidate.state,
            "candidate_commit": candidate.candidate_commit,
            "changed_files": list(candidate.changed_files),
            "out_of_scope_files": list(candidate.out_of_scope_files),
            "waiting_for": list(candidate.waiting_for),
            "blocking_reason": candidate.blocking_reason,
            "submission_notes": list(candidate.submission_notes),
            "queue_path": summary["queue_path"],
            "rounds_table": summary["rounds_table"],
        }
    )


async def _merge_queue_process_handler(args: MergeQueueProcessArgs, context: ToolContext) -> str:
    try:
        queue = await run_thread_settled(MergeQueue, Path(context.root), target_ref=args.target_ref)
        runner = ToolchainAcceptanceRunner(
            acceptance_map=args.acceptance_map,
            targets=args.targets,
            checks=args.checks,
            timeout_seconds=args.timeout_seconds,
            max_issues=args.max_issues,
        )
        report = await queue.process(runner, context=context, retry_failed=args.retry_failed)
        summary = await asyncio.to_thread(_contract_snapshot, queue, args.detail)
    except (TaskContractError, MergeQueueError) as exc:
        return _error(exc)
    return _dump(
        {
            "ok": True,
            "target_head": report.target_head,
            "target_previous_head": report.target_previous_head,
            "target_moved": report.target_moved,
            "passed": report.passed,
            "messages": list(report.messages),
            "waiting": list(report.waiting),
            "rounds": [_round_payload(item, args.detail) for item in report.rounds],
            "rounds_table": render_rounds_table(report.rounds),
            "rounds_table_all": summary["rounds_table"],
            "candidates": summary["candidates"],
            "queue_path": report.queue_path,
        }
    )


async def _merge_queue_status_handler(args: MergeQueueStatusArgs, context: ToolContext) -> str:
    def _run_sync() -> dict[str, Any]:
        queue_path = Path(context.root) / ".xsgent" / "merge-queue.json"
        if not queue_path.exists():
            return {
                "ok": True,
                "initialized": False,
                "queue_path": str(queue_path),
                "candidates": {},
                "waiting": [],
                "rounds": [],
                "rounds_table": render_rounds_table([]),
                "messages": ["合并队列尚未初始化；先调用 merge_queue_submit 登记候选"],
            }
        queue = MergeQueue(Path(context.root))
        summary = _contract_snapshot(queue, args.detail)
        summary["rounds"] = [_round_payload(item, args.detail) for item in queue.state.rounds]
        summary["ok"] = True
        summary["initialized"] = True
        return summary

    try:
        payload = await run_thread_settled(_run_sync)
    except MergeQueueError as exc:
        return _error(exc)
    return _dump(payload)


async def _merge_queue_deliver_handler(args: MergeQueueDeliverArgs, context: ToolContext) -> str:
    cancel_event = Event()

    def _run_sync() -> tuple[Any, str]:
        queue = MergeQueue(Path(context.root), target_ref=args.target_ref)
        report = queue.deliver(
            merge_permission=args.merge_permission,
            task_ids=args.task_ids,
            _cancel_event=cancel_event,
        )
        rounds_table = render_rounds_table(queue.state.rounds) if args.detail != "brief" else ""
        return report, rounds_table

    try:
        worker = asyncio.create_task(asyncio.to_thread(_run_sync))
        report, rounds_table = await await_settled_worker(worker, cancel_event=cancel_event)
    except (TaskContractError, MergeQueueError) as exc:
        return _error(exc)
    payload = report.model_dump(mode="json")
    if not args.include_patch:
        payload["patch"] = f"<已省略 {len(report.patch)} 字符的补丁；include_patch=true 可查看>"
    if args.detail == "brief":
        payload["test_report"] = {
            key: report.test_report.get(key)
            for key in ("round", "target_head", "combo_commit", "verified_ref", "tasks", "passed")
        }
    elif args.detail == "summary":
        test_report = dict(report.test_report)
        test_report.pop("checks", None)
        test_report["checks_omitted"] = len(report.test_report.get("checks", []) or [])
        payload["test_report"] = test_report
    if rounds_table:
        payload["rounds_table"] = rounds_table
    payload["ok"] = True
    return _dump(payload)


_TASK_CONTRACT_PLAN_DESCRIPTION = (
    "校验任务契约（设计 0024 §4.2）并输出依赖图调度计划：解析并规范化字段、检测重复任务 id、"
    "未知依赖与依赖环（环路径可定位），按 Expand and Contract 拓扑分层给出并行分组。"
    "只读工具，不创建分支、不修改队列。"
)

_MERGE_QUEUE_SUBMIT_DESCRIPTION = (
    "把任务候选连同任务契约登记到本地合并队列（.xsgent/merge-queue.json）："
    "核对起点、实际写入范围（含新增文件，超出 write_scope 单列）与关键读取依赖，"
    "记录候选标识；依赖尚未齐备时候选进入 waiting，不会误判为独立缺陷。"
    "只登记，不修改目标分支。"
)

_MERGE_QUEUE_PROCESS_DESCRIPTION = (
    "执行一轮本地合并队列验收（设计 0024 §4.4）：依赖未齐备时等待；就绪后在隔离 git worktree "
    "中基于目标分支组合候选（M + A + B…），调用阶段 1 的 verify 运行集成验收；"
    "失败时保留最小失败用例、真实输出与候选标识，生成交给对应任务的最小复现；"
    "目标分支前进（M→M′）后自动在新基线上重建并重新验证；每轮写入轮次表"
    "（候选组合、实际观察、调度器动作）并记录已验收候选与证据引用。不修改目标分支。"
)

_MERGE_QUEUE_STATUS_DESCRIPTION = (
    "查询本地合并队列状态：目标引用与基线、候选状态（waiting/queued/passed/failed/stale/…）、"
    "等待原因、最近失败与最小复现、历史轮次表（Markdown）与交付记录。只读工具。"
)

_MERGE_QUEUE_DELIVER_DESCRIPTION = (
    "交付前核对实际目标 HEAD 与已验证候选起点是否一致：不一致时拦截并把候选标为 stale，"
    "要求重新运行 merge_queue_process 重建与重验；核对 write_scope 越界授权；"
    "输出补丁、测试报告与剩余风险。默认无合并权限，不修改目标分支、不 push；"
    "未显式提供 merge_permission=true 时只交付补丁与报告。"
)


def register_queue_tools(registry: ToolRegistry) -> None:
    """把阶段 2 任务契约与合并队列工具注册到工具表。"""
    registry.register(
        Tool(
            name="task_contract_plan",
            description=_TASK_CONTRACT_PLAN_DESCRIPTION,
            args_model=TaskContractPlanArgs,
            handler=_task_contract_plan_handler,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="merge_queue_submit",
            description=_MERGE_QUEUE_SUBMIT_DESCRIPTION,
            args_model=MergeQueueSubmitArgs,
            handler=_merge_queue_submit_handler,
        )
    )
    registry.register(
        Tool(
            name="merge_queue_process",
            description=_MERGE_QUEUE_PROCESS_DESCRIPTION,
            args_model=MergeQueueProcessArgs,
            handler=_merge_queue_process_handler,
        )
    )
    registry.register(
        Tool(
            name="merge_queue_status",
            description=_MERGE_QUEUE_STATUS_DESCRIPTION,
            args_model=MergeQueueStatusArgs,
            handler=_merge_queue_status_handler,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="merge_queue_deliver",
            description=_MERGE_QUEUE_DELIVER_DESCRIPTION,
            args_model=MergeQueueDeliverArgs,
            handler=_merge_queue_deliver_handler,
        )
    )
