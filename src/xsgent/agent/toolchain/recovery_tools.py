"""阶段 3 工具入口：检查点、任务租约、失败回放熔断、外部操作核对与分叉比较。

全部工具只表达语义，持久化均使用工作区 ``.xsgent/`` 下的原子 JSON：

- ``checkpoint_create`` / ``checkpoint_restore`` / ``checkpoint_list``：三位置创建检查点、
  恢复前核对代码/配置/依赖并保留工程证据；
- ``task_lease_acquire`` / ``task_lease_renew`` / ``task_lease_validate`` /
  ``task_lease_status``：任务租约与代次校验（失效实例的新写入被拒收）；
- ``failure_replay``：回放失败样例并执行重复失败熔断；
- ``external_op_check``：外部操作日志与未确认操作的状态核对；
- ``checkpoint_fork``：从同一检查点分叉并用同一套验收条件比较路径。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from xsgent.agent.toolchain.checkpoint import (
    CheckpointError,
    CheckpointManager,
    LeaseStamp,
    checkpoint_context_text,
)
from xsgent.agent.toolchain.fork import (
    ForkError,
    ForkManager,
    ToolchainForkAcceptanceRunner,
)
from xsgent.agent.toolchain.lease import LeaseError, TaskLeaseManager
from xsgent.agent.toolchain.replay import (
    ExternalOperation,
    ExternalOperationManager,
    ExternalQueryFn,
    FailureReplayManager,
    FailureSample,
    FailureSignature,
    ReplayError,
    ReplayOutcome,
    build_signature,
)
from xsgent.agent.toolchain.runner import ExecSpec, RawExecution, SandboxedRunner
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry, shell_argv

DetailLevel = Literal["brief", "summary", "full"]


def _dump(payload: dict[str, Any]) -> str:
    """把结构化结果序列化为模型可读的 JSON 文本。"""
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _error(exc: CheckpointError | LeaseError | ReplayError | ForkError) -> str:
    return _dump(exc.to_dict())


class CheckpointCreateArgs(BaseModel):
    """``checkpoint_create`` 参数：在指定位置创建检查点。"""

    position: Literal[
        "contract_confirmed",
        "independent_verification_passed",
        "integration_failed",
    ] = Field(description="检查点位置（三选一）：契约确认 / 独立验证通过 / 集成失败。")
    task_id: str | None = Field(default=None, description="可选：任务 id；给出租约凭据时必填。")
    contract: dict[str, Any] | None = Field(default=None, description="可选：任务契约对象快照。")
    candidate_commit: str | None = Field(
        default=None,
        description="可选：候选提交引用；省略时记录当前 HEAD。",
    )
    completed_checks: list[dict[str, Any] | str] = Field(
        default_factory=list,
        description="已完成检查列表（字符串或 {name, passed, evidence_ref, detail}）。",
    )
    failure_samples: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "失败样例列表：test/file/line/outcome/message/command/evidence_ref/raw_output 等。"
        ),
    )
    remaining_budget: dict[str, Any] | None = Field(
        default=None,
        description="剩余预算：{tokens, turns, time_seconds, extra}。",
    )
    open_questions: list[str] = Field(default_factory=list, description="待决问题列表。")
    critical_inputs: list[str] = Field(
        default_factory=list,
        description="关键读取依赖路径列表（文件/目录），用于恢复时核对依赖是否变化。",
    )
    adapters: list[str] = Field(
        default_factory=list,
        description="验证环境涉及的适配器名称（如 ruff/pyright/pytest），用于配置指纹。",
    )
    tool_versions: dict[str, str] | None = Field(
        default=None,
        description="可选：工具版本映射，用于验证环境标识。",
    )
    evidence_refs: list[str] = Field(default_factory=list, description="证据引用列表。")
    lease_id: str | None = Field(default=None, description="可选：写入检查点的租约 id。")
    holder: str | None = Field(default=None, description="可选：租约持有者。")
    epoch: int | None = Field(default=None, ge=1, description="可选：租约代次。")
    notes: list[str] = Field(default_factory=list, description="可选：补充说明。")


class CheckpointRestoreArgs(BaseModel):
    """``checkpoint_restore`` 参数：恢复前核对现场并保留证据。"""

    checkpoint_id: str = Field(description="检查点编号（如 cp-0001）。")
    require_recoverable: bool = Field(
        default=False,
        description="为 true 时，若代码/配置/依赖已变化则直接返回 CHECKPOINT_STALE 错误。",
    )


class CheckpointListArgs(BaseModel):
    """``checkpoint_list`` 参数。"""

    detail: DetailLevel = Field(
        default="summary",
        description="brief=仅摘要；summary=附待决问题与证据引用；full=附完整检查点 JSON。",
    )


class TaskLeaseAcquireArgs(BaseModel):
    """``task_lease_acquire`` 参数：领取任务租约。"""

    task_id: str = Field(description="任务 id。")
    holder: str = Field(description="持有者标识（如分支/实例 id）。")
    ttl_seconds: float | None = Field(
        default=None,
        gt=0,
        description="可选：租约有效时长（秒）；省略时用默认值。",
    )


class TaskLeaseRenewArgs(BaseModel):
    """``task_lease_renew`` 参数：当前代次持有者续约。"""

    task_id: str = Field(description="任务 id。")
    lease_id: str = Field(description="租约 id。")
    holder: str = Field(description="持有者标识。")
    epoch: int = Field(ge=1, description="租约代次。")
    ttl_seconds: float | None = Field(default=None, gt=0, description="可选：新的有效时长（秒）。")


class TaskLeaseValidateArgs(BaseModel):
    """``task_lease_validate`` 参数：提交候选/写入前校验租约代次。"""

    task_id: str = Field(description="任务 id。")
    lease_id: str = Field(description="租约 id。")
    holder: str = Field(description="持有者标识。")
    epoch: int = Field(ge=1, description="租约代次。")


class TaskLeaseStatusArgs(BaseModel):
    """``task_lease_status`` 参数。"""

    task_id: str | None = Field(default=None, description="可选：只查询指定任务。")


class FailureReplayArgs(BaseModel):
    """``failure_replay`` 参数：记录或回放失败样例并做重复失败熔断。"""

    sample: dict[str, Any] = Field(
        description=(
            "失败样例：case（最小失败用例/命令）、command 或 argv、environment、"
            "signature{case, exit_code, error_line, rule}（省略时由 case/exit_code/"
            "error_line/raw_output/rule 构造）、evidence_ref、excluded_hypotheses。"
        ),
    )
    evidence: list[str] = Field(
        default_factory=list,
        description="本次出现的新证据键（如新日志摘要/新排除结论）；无新证据时同失败会被暂停重试。",
    )
    excluded_hypotheses: list[str] = Field(
        default_factory=list,
        description="已排除假设列表。",
    )
    remaining_budget: dict[str, Any] | None = Field(
        default=None,
        description="剩余预算：{tokens, turns, time_seconds, extra}。",
    )
    execute: bool = Field(
        default=True,
        description=(
            "为 true 且样例含 command/argv 时经沙箱执行层回放并比较失败特征；"
            "为 false 时只记录本次失败出现并判断是否暂停重试。"
        ),
    )
    timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        le=600.0,
        description="回放命令超时秒数。",
    )


class ExternalOpCheckArgs(BaseModel):
    """``external_op_check`` 参数：外部操作日志与状态核对。"""

    action: Literal["record_issued", "confirm", "check"] = Field(
        description="record_issued=记录已发出但未确认；confirm=记录已确认；check=查询状态并决定是否可重放。",
    )
    operation_id: str | None = Field(default=None, description="操作 id（confirm/check 必填）。")
    kind: str = Field(default="", description="操作类别（如 publish/notify/db_write）。")
    target: str = Field(default="", description="外部目标（脱敏描述即可）。")
    description: str = Field(default="", description="可选：操作说明。")
    idempotent: bool = Field(default=False, description="是否可证明幂等。")
    dedupe_key: str | None = Field(default=None, description="可靠去重键；非空视为有去重机制。")
    observed_state: str | None = Field(
        default=None,
        description=(
            "check 时实际查询到的状态：applied / not_applied / unknown；"
            "省略或无法确认一律按 unknown 处理（停止重放并报告不确定性）。"
        ),
    )
    confirmation_ref: str | None = Field(default=None, description="confirm 时的确认引用。")


class CheckpointForkArgs(BaseModel):
    """``checkpoint_fork`` 参数：从同一检查点分叉并比较路径。"""

    checkpoint_id: str = Field(description="检查点编号。")
    acceptance: list[str] | None = Field(
        default=None,
        description="验收条目（同一检查点固定不变）；省略时沿用契约 acceptance 或默认条件。",
    )
    criteria: dict[str, Any] | None = Field(
        default=None,
        description="可选：附加验收标准（同一检查点固定不变）。",
    )
    paths: list[dict[str, Any] | str] = Field(
        default_factory=list,
        description=(
            "分叉路径：字符串标签，或 "
            "{label, candidate_commit/candidate_ref, workspace, description}。"
        ),
    )
    compare: bool = Field(
        default=True,
        description="为 true 时立即用同一套验收条件比较全部路径；为 false 时只登记路径。",
    )
    targets: list[str] | None = Field(
        default=None,
        description="可选：默认 verify 验收时的测试目标。",
    )


# ---------------------------------------------------------------------------
# 处理器
# ---------------------------------------------------------------------------


async def _checkpoint_create_handler(args: CheckpointCreateArgs, context: ToolContext) -> str:
    root = Path(context.root)
    manager = CheckpointManager(root)
    lease_stamp: LeaseStamp | None = None
    lease_fields = (args.lease_id, args.holder, args.epoch)
    if any(value is not None for value in lease_fields):
        if not args.task_id or args.lease_id is None or args.holder is None or args.epoch is None:
            return _dump(
                {
                    "ok": False,
                    "error": {
                        "code": "LEASE_INVALID",
                        "message": "提供租约凭据时必须同时给出 task_id / lease_id / holder / epoch",
                    },
                }
            )
        lease_stamp = LeaseStamp(
            task_id=args.task_id,
            lease_id=args.lease_id,
            holder=args.holder,
            epoch=args.epoch,
        )
    try:
        checkpoint = manager.create(
            args.position,
            task_id=args.task_id,
            contract=args.contract,
            candidate_commit=args.candidate_commit,
            completed_checks=args.completed_checks,
            failure_samples=args.failure_samples,
            remaining_budget=args.remaining_budget,
            open_questions=args.open_questions,
            critical_inputs=args.critical_inputs,
            adapters=args.adapters,
            tool_versions=args.tool_versions,
            evidence_refs=args.evidence_refs,
            notes=args.notes,
            lease=lease_stamp,
        )
    except (CheckpointError, LeaseError, ValidationError) as exc:
        if isinstance(exc, (CheckpointError, LeaseError)):
            return _error(exc)
        return _dump(
            {
                "ok": False,
                "error": {"code": "CHECKPOINT_INVALID", "message": f"检查点参数不合法：{exc}"},
            }
        )
    return _dump(
        {
            "ok": True,
            "checkpoint_id": checkpoint.checkpoint_id,
            "path": str(manager.store.path_for(checkpoint.checkpoint_id)),
            "checkpoint": checkpoint.model_dump(mode="json"),
        }
    )


async def _checkpoint_restore_handler(args: CheckpointRestoreArgs, context: ToolContext) -> str:
    manager = CheckpointManager(Path(context.root))
    try:
        report = manager.restore(args.checkpoint_id, require_recoverable=args.require_recoverable)
    except CheckpointError as exc:
        return _error(exc)
    report["summary_text"] = checkpoint_context_text(report)
    return _dump(report)


async def _checkpoint_list_handler(args: CheckpointListArgs, context: ToolContext) -> str:
    manager = CheckpointManager(Path(context.root))
    items = manager.store.list()
    summaries: list[dict[str, Any]] = []
    for item in items:
        if args.detail == "full":
            summaries.append(item.model_dump(mode="json"))
        elif args.detail == "summary":
            summaries.append(item.summary())
        else:
            summaries.append(
                {
                    "checkpoint_id": item.checkpoint_id,
                    "position": item.position,
                    "created_at": item.created_at,
                    "candidate_commit": item.candidate_commit,
                }
            )
    return _dump(
        {
            "ok": True,
            "count": len(summaries),
            "checkpoints": summaries,
            "directory": str(manager.store.directory),
        }
    )


async def _task_lease_acquire_handler(args: TaskLeaseAcquireArgs, context: ToolContext) -> str:
    manager = TaskLeaseManager(Path(context.root))
    try:
        lease = manager.acquire(args.task_id, args.holder, ttl_seconds=args.ttl_seconds)
    except LeaseError as exc:
        return _error(exc)
    return _dump({"ok": True, "lease": lease.to_dict()})


async def _task_lease_renew_handler(args: TaskLeaseRenewArgs, context: ToolContext) -> str:
    manager = TaskLeaseManager(Path(context.root))
    try:
        lease = manager.renew(
            args.task_id,
            args.lease_id,
            args.holder,
            args.epoch,
            ttl_seconds=args.ttl_seconds,
        )
    except LeaseError as exc:
        return _error(exc)
    return _dump({"ok": True, "lease": lease.to_dict()})


async def _task_lease_validate_handler(args: TaskLeaseValidateArgs, context: ToolContext) -> str:
    manager = TaskLeaseManager(Path(context.root))
    try:
        lease = manager.validate(args.task_id, args.lease_id, args.holder, args.epoch)
    except LeaseError as exc:
        return _error(exc)
    return _dump(
        {
            "ok": True,
            "lease": lease.to_dict(),
            "message": (
                f"租约有效：任务 {lease.task_id} holder={lease.holder} epoch={lease.epoch}"
            ),
        }
    )


async def _task_lease_status_handler(args: TaskLeaseStatusArgs, context: ToolContext) -> str:
    manager = TaskLeaseManager(Path(context.root))
    try:
        data = manager.status(args.task_id)
    except LeaseError as exc:
        return _error(exc)
    data["ok"] = True
    return _dump(data)


class _SandboxReplayExecutor:
    """默认回放执行器：经公共沙箱执行层运行样例命令并提取输出。"""

    def __init__(self, context: ToolContext, timeout_seconds: float) -> None:
        self.context = context
        self.timeout_seconds = timeout_seconds

    async def __call__(self, sample: FailureSample) -> ReplayOutcome:
        if sample.argv:
            argv = list(sample.argv)
        elif sample.command:
            argv = shell_argv(sample.command)
        else:
            return ReplayOutcome(passed=False, exit_code=None, output=sample.raw_output)
        runner = SandboxedRunner()
        spec = ExecSpec(
            name=sample.signature.case,
            source="replay",
            argv=argv,
            timeout_seconds=self.timeout_seconds,
        )
        raw: RawExecution = await runner.run(spec, self.context)
        output = "\n".join(part for part in (raw.stdout, raw.stderr, raw.error or "") if part)
        if raw.timed_out:
            exit_code = 124
        elif raw.denied:
            exit_code = 126
        elif raw.missing:
            exit_code = 127
        else:
            exit_code = raw.exit_code
        error_line = output.strip().splitlines()[-1] if output.strip() else ""
        passed = (
            raw.exit_code == 0
            and not raw.timed_out
            and not raw.denied
            and not raw.missing
            and raw.error is None
        )
        return ReplayOutcome(
            passed=passed, exit_code=exit_code, output=output, error_line=error_line
        )


def _parse_failure_sample(raw: dict[str, Any]) -> FailureSample:
    data = dict(raw)
    case = str(data.get("case") or data.get("test") or data.get("command") or "").strip()
    if not case and data.get("argv"):
        case = " ".join(str(item) for item in data.get("argv") or [])
    if not case:
        case = "unknown-case"
    signature_raw = data.get("signature")
    if isinstance(signature_raw, FailureSignature):
        signature = signature_raw
    elif isinstance(signature_raw, dict) and signature_raw.get("case"):
        signature = FailureSignature.model_validate(signature_raw)
    else:
        output = str(
            data.get("raw_output")
            or data.get("output")
            or data.get("message")
            or (signature_raw or {}).get("error_line")
            or ""
        )
        signature = build_signature(
            case,
            exit_code=data.get("exit_code"),
            output=output,
            error_line=(signature_raw or {}).get("error_line")
            if isinstance(signature_raw, dict)
            else data.get("error_line"),
            rule=(signature_raw or {}).get("rule")
            if isinstance(signature_raw, dict)
            else data.get("rule"),
        )
    environment = data.get("environment") or {}
    if not isinstance(environment, dict):
        environment = {"id": str(environment)}
    argv = data.get("argv")
    return FailureSample(
        sample_id=str(
            data.get("sample_id")
            or "sample-" + hashlib.sha256(case.encode("utf-8")).hexdigest()[:8]
        ),
        case=case,
        command=str(data["command"]) if data.get("command") else None,
        argv=[str(item) for item in argv] if isinstance(argv, list) else None,
        environment=environment,
        signature=signature,
        evidence_ref=str(data["evidence_ref"]) if data.get("evidence_ref") else None,
        excluded_hypotheses=[str(item) for item in data.get("excluded_hypotheses") or []],
        message=str(data.get("message") or ""),
        raw_output=str(data.get("raw_output") or ""),
    )


async def _failure_replay_handler(args: FailureReplayArgs, context: ToolContext) -> str:
    try:
        sample = _parse_failure_sample(args.sample)
        manager = FailureReplayManager(Path(context.root))
        evidence = list(args.evidence)
        if sample.evidence_ref:
            evidence.append(sample.evidence_ref)
        can_execute = bool(sample.command or sample.argv)
        if args.execute and can_execute:
            executor = _SandboxReplayExecutor(context, args.timeout_seconds)
            decision = await manager.replay(
                sample,
                executor,
                evidence=evidence,
                excluded_hypotheses=args.excluded_hypotheses,
                remaining_budget=args.remaining_budget,
            )
        else:
            decision = manager.record_failure(
                sample,
                evidence=evidence,
                excluded_hypotheses=args.excluded_hypotheses,
                remaining_budget=args.remaining_budget,
            )
    except ReplayError as exc:
        return _error(exc)
    except ValidationError as exc:
        return _dump(
            {
                "ok": False,
                "error": {"code": "REPLAY_INVALID", "message": f"失败样例参数不合法：{exc}"},
            }
        )
    payload = decision.model_dump(mode="json")
    payload["ok"] = True
    return _dump(payload)


async def _external_op_check_handler(args: ExternalOpCheckArgs, context: ToolContext) -> str:
    manager = ExternalOperationManager(Path(context.root))
    try:
        if args.action == "record_issued":
            if not args.kind:
                return _dump(
                    {
                        "ok": False,
                        "error": {
                            "code": "EXTERNAL_OP_INVALID",
                            "message": "record_issued 需要 kind",
                        },
                    }
                )
            operation = manager.record_issued(
                args.kind,
                args.target,
                operation_id=args.operation_id,
                description=args.description,
                idempotent=args.idempotent,
                dedupe_key=args.dedupe_key,
            )
            return _dump({"ok": True, "operation": operation.model_dump(mode="json")})
        if args.action == "confirm":
            if not args.operation_id:
                return _dump(
                    {
                        "ok": False,
                        "error": {
                            "code": "EXTERNAL_OP_INVALID",
                            "message": "confirm 需要 operation_id",
                        },
                    }
                )
            operation = manager.confirm(args.operation_id, confirmation_ref=args.confirmation_ref)
            return _dump({"ok": True, "operation": operation.model_dump(mode="json")})
        if not args.operation_id:
            return _dump(
                {
                    "ok": False,
                    "error": {"code": "EXTERNAL_OP_INVALID", "message": "check 需要 operation_id"},
                }
            )
        query: ExternalQueryFn | None = None
        if args.observed_state is not None:
            observed = args.observed_state

            def query_observed(op: ExternalOperation) -> str:
                del op
                return observed

            query = query_observed
        decision = manager.check(args.operation_id, query)
    except ReplayError as exc:
        return _error(exc)
    return _dump(decision.model_dump(mode="json"))


async def _checkpoint_fork_handler(args: CheckpointForkArgs, context: ToolContext) -> str:
    manager = ForkManager(Path(context.root))
    try:
        session = manager.fork(
            args.checkpoint_id,
            acceptance=args.acceptance,
            criteria=args.criteria,
            paths=args.paths,
        )
        if not args.compare:
            payload: dict[str, Any] = {
                "ok": True,
                "checkpoint_id": session.checkpoint_id,
                "acceptance": list(session.acceptance),
                "acceptance_fingerprint": session.acceptance_fingerprint,
                "paths": [item.model_dump(mode="json") for item in session.paths],
                "compared": False,
            }
            return _dump(payload)
        runner = ToolchainForkAcceptanceRunner(context=context, targets=args.targets)
        comparison = await manager.compare(args.checkpoint_id, runner)
    except (ForkError, CheckpointError) as exc:
        return _error(exc)
    payload = comparison.model_dump(mode="json")
    payload["comparison"] = True
    return _dump(payload)


_CHECKPOINT_CREATE_DESCRIPTION = (
    "在契约确认 / 独立验证通过 / 集成失败三个位置创建工程检查点并原子持久化到 "
    ".xsgent/checkpoints/：保存候选提交与尚未提交的工作区变更（没有时明确声明无）、"
    "验证环境标识（snapshot / 配置指纹 / 工作区身份 / 工具版本）、已完成检查、失败样例、"
    "剩余预算与待决问题。给出 lease_id/holder/epoch 时会校验任务租约代次，拒绝失效实例的新写入。"
)

_CHECKPOINT_RESTORE_DESCRIPTION = (
    "从检查点恢复：先核对代码（HEAD 与工作区 diff）、配置指纹与关键依赖指纹是否变化，"
    "给出 recoverable / needs_rebuild 的明确结论；无论是否需重建，检查点里的失败样例、"
    "已完成检查、证据引用、待决问题与剩余预算都会完整保留，不因上下文压缩丢失。"
)

_CHECKPOINT_LIST_DESCRIPTION = "列出工作区 .xsgent/checkpoints/ 中的检查点摘要。只读工具。"

_TASK_LEASE_ACQUIRE_DESCRIPTION = (
    "领取任务级租约（lease_id / holder / epoch / 到期时间）；已有未过期租约时拒绝，"
    "过期或释放后重新分配并递增代次，用于子 Agent 退出后的任务接管。"
)

_TASK_LEASE_RENEW_DESCRIPTION = (
    "当前代次持有者续约，延长任务租约到期时间；旧代次或过期租约会被拒绝。"
)

_TASK_LEASE_VALIDATE_DESCRIPTION = (
    "校验任务租约代次：提交候选或写入检查点前确认代次为当前值且未过期；"
    "旧代次 / 已过期 / 持有者不匹配会返回明确错误码。只读工具。"
)

_TASK_LEASE_STATUS_DESCRIPTION = "查询任务租约状态（含过期实时标记）。只读工具。"

_FAILURE_REPLAY_DESCRIPTION = (
    "记录或回放失败样例（最小失败用例/命令/环境标识 + 稳定失败特征：用例名 + 退出码 + "
    "关键错误行/规则）。同一失败重复出现且未产生新证据时暂停自动重试并返回最小案例、"
    "已排除假设与剩余预算；提供新证据后才允许继续重试。"
)

_EXTERNAL_OP_CHECK_DESCRIPTION = (
    "外部操作日志与核对：操作已发出但未收到确认时先查询实际状态；查询确认已生效则不重放，"
    "无法确认时停止重放并报告不确定性；只有可证明幂等或具有可靠去重机制的操作才允许自动重放，"
    "非幂等操作不得自动重放。"
)

_CHECKPOINT_FORK_DESCRIPTION = (
    "从同一检查点分叉多条探索路径，每条记录候选/结果，并用同一套验收条件"
    "（验收条目与标准指纹固定，可复用 verify）比较，不允许给不同路径换用不同验收标准。"
)


def register_recovery_tools(registry: ToolRegistry) -> None:
    """把阶段 3 检查点、租约、回放、外部操作核对与分叉工具注册到工具表。"""
    registry.register(
        Tool(
            name="checkpoint_create",
            description=_CHECKPOINT_CREATE_DESCRIPTION,
            args_model=CheckpointCreateArgs,
            handler=_checkpoint_create_handler,
        )
    )
    registry.register(
        Tool(
            name="checkpoint_restore",
            description=_CHECKPOINT_RESTORE_DESCRIPTION,
            args_model=CheckpointRestoreArgs,
            handler=_checkpoint_restore_handler,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="checkpoint_list",
            description=_CHECKPOINT_LIST_DESCRIPTION,
            args_model=CheckpointListArgs,
            handler=_checkpoint_list_handler,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="task_lease_acquire",
            description=_TASK_LEASE_ACQUIRE_DESCRIPTION,
            args_model=TaskLeaseAcquireArgs,
            handler=_task_lease_acquire_handler,
        )
    )
    registry.register(
        Tool(
            name="task_lease_renew",
            description=_TASK_LEASE_RENEW_DESCRIPTION,
            args_model=TaskLeaseRenewArgs,
            handler=_task_lease_renew_handler,
        )
    )
    registry.register(
        Tool(
            name="task_lease_validate",
            description=_TASK_LEASE_VALIDATE_DESCRIPTION,
            args_model=TaskLeaseValidateArgs,
            handler=_task_lease_validate_handler,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="task_lease_status",
            description=_TASK_LEASE_STATUS_DESCRIPTION,
            args_model=TaskLeaseStatusArgs,
            handler=_task_lease_status_handler,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="failure_replay",
            description=_FAILURE_REPLAY_DESCRIPTION,
            args_model=FailureReplayArgs,
            handler=_failure_replay_handler,
        )
    )
    registry.register(
        Tool(
            name="external_op_check",
            description=_EXTERNAL_OP_CHECK_DESCRIPTION,
            args_model=ExternalOpCheckArgs,
            handler=_external_op_check_handler,
        )
    )
    registry.register(
        Tool(
            name="checkpoint_fork",
            description=_CHECKPOINT_FORK_DESCRIPTION,
            args_model=CheckpointForkArgs,
            handler=_checkpoint_fork_handler,
        )
    )
