"""失败样例回放、重复失败熔断与外部操作核对（设计 0024 §6 表第 3、4 行）。

- 失败样例记录最小失败用例/命令、环境标识与**稳定可比较的失败特征**（用例名 + 退出码 +
  关键错误行/规则）。回放得到同样失败特征时计入重复；同一失败重复出现且未产生新证据时
  暂停自动重试，返回最小案例、已排除假设与剩余预算；新证据出现后才允许继续重试。
- 外部操作日志：操作已发出但未收到确认时先查询实际状态（查询函数可注入），无法确认时
  停止重放并报告不确定性；自动重试仅限可证明幂等或具有可靠去重机制的操作，非幂等操作
  不得自动重放。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from xsgent.agent.git_state import ensure_excluded, open_repo
from xsgent.agent.worktrees import atomic_write_json

REPLAY_SCHEMA_VERSION = 1
REPLAY_RELATIVE_PATH = Path(".xsgent") / "failure-replay.json"
EXTERNAL_OPS_SCHEMA_VERSION = 1
EXTERNAL_OPS_RELATIVE_PATH = Path(".xsgent") / "external-operations.json"
MAX_SIGNATURE_OUTPUT_CHARS = 240

ERR_REPLAY_LOAD_FAILED = "REPLAY_LOAD_FAILED"
ERR_REPLAY_INVALID = "REPLAY_INVALID"
ERR_EXTERNAL_LOAD_FAILED = "EXTERNAL_OP_LOAD_FAILED"
ERR_EXTERNAL_NOT_FOUND = "EXTERNAL_OP_NOT_FOUND"
ERR_EXTERNAL_INVALID = "EXTERNAL_OP_INVALID"

Clock = Callable[[], datetime]
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_WHITESPACE_RE = re.compile(r"\s+")
_KEY_LINE_HINTS = ("error", "exception", "failed", "assert", "traceback", "fatal")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class ReplayError(Exception):
    """回放/外部操作记录错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        next_action: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message
        self.next_action = next_action
        self.data = data or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
            "data": self.data,
        }


def normalize_error_line(text: str) -> str:
    """规范化关键错误行：去 ANSI、折叠空白、截断，保证稳定可比。"""
    cleaned = _ANSI_RE.sub("", text or "")
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    chosen = ""
    for line in lines:
        lowered = line.lower()
        if any(hint in lowered for hint in _KEY_LINE_HINTS):
            chosen = line
            break
    if not chosen and lines:
        chosen = lines[0]
    normalized = _WHITESPACE_RE.sub(" ", chosen).strip()[:MAX_SIGNATURE_OUTPUT_CHARS]
    return normalized


class FailureSignature(BaseModel):
    """稳定失败特征：用例名 + 退出码 + 关键错误行/规则。"""

    case: str
    exit_code: int | None = None
    error_line: str = ""
    rule: str | None = None

    def fingerprint(self) -> str:
        """把失败特征哈希成可比较的稳定指纹。"""
        payload = {
            "case": self.case.strip(),
            "exit_code": self.exit_code,
            "error_line": normalize_error_line(self.error_line),
            "rule": self.rule.strip() if self.rule else None,
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def matches(self, other: FailureSignature) -> bool:
        """两个失败特征是否相同。"""
        return self.fingerprint() == other.fingerprint()


def build_signature(
    case: str,
    *,
    exit_code: int | None = None,
    output: str = "",
    error_line: str | None = None,
    rule: str | None = None,
) -> FailureSignature:
    """由最小失败用例、退出码与真实输出构造稳定失败特征。"""
    line = normalize_error_line(error_line if error_line is not None else output)
    return FailureSignature(case=case.strip(), exit_code=exit_code, error_line=line, rule=rule)


class FailureSample(BaseModel):
    """可回放的最小失败样例。"""

    sample_id: str = Field(default_factory=lambda: f"sample-{uuid.uuid4().hex[:8]}")
    case: str
    command: str | None = None
    argv: list[str] | None = None
    environment: dict[str, Any] = Field(default_factory=dict)
    signature: FailureSignature
    evidence_ref: str | None = None
    excluded_hypotheses: list[str] = Field(default_factory=list)
    message: str = ""
    raw_output: str = ""


class ReplayOutcome(BaseModel):
    """一次失败样例回放的实际结果。"""

    passed: bool
    exit_code: int | None = None
    output: str = ""
    error_line: str | None = None
    rule: str | None = None
    evidence_ref: str | None = None


class ReplayExecutor(Protocol):
    """可注入的回放执行器（测试使用 fake，默认走沙箱执行层）。"""

    async def __call__(self, sample: FailureSample) -> ReplayOutcome: ...


class FailureRecord(BaseModel):
    """同类失败特征的累计记录（熔断状态）。"""

    fingerprint: str
    signature: FailureSignature
    occurrences: int = 0
    first_seen_at: str = ""
    last_seen_at: str = ""
    evidence_keys: list[str] = Field(default_factory=list)
    excluded_hypotheses: list[str] = Field(default_factory=list)
    sample: FailureSample | None = None
    paused: bool = False


class ReplayBook(BaseModel):
    schema_version: int = REPLAY_SCHEMA_VERSION
    records: dict[str, FailureRecord] = Field(default_factory=dict)


class ReplayDecision(BaseModel):
    """一次失败记录/回放后的熔断决策。"""

    allowed: bool
    paused: bool
    action: Literal["proceed", "pause_retry", "not_reproduced"]
    reason: str
    fingerprint: str
    case: str
    occurrences: int
    matched: bool | None = None
    observed_signature: FailureSignature | None = None
    minimal_sample: FailureSample
    excluded_hypotheses: list[str] = Field(default_factory=list)
    remaining_budget: dict[str, Any] = Field(default_factory=dict)
    next_action: str = ""


class FailureReplayManager:
    """失败样例记录、回放与重复失败熔断（持久化原子写）。"""

    def __init__(
        self,
        root: Path,
        *,
        clock: Clock | None = None,
        path: Path | None = None,
    ) -> None:
        self.root = root.resolve()
        self.clock: Clock = clock or _utc_now
        self.path = path or (self.root / REPLAY_RELATIVE_PATH)

    def _now(self, now: datetime | None = None) -> datetime:
        return (now or self.clock()).astimezone(UTC)

    def _load(self) -> ReplayBook:
        if not self.path.is_file():
            return ReplayBook()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ReplayError(
                ERR_REPLAY_LOAD_FAILED,
                f"失败回放记录损坏或无法读取：{self.path}",
                next_action="检查 .xsgent/failure-replay.json",
            ) from exc
        if not isinstance(raw, dict) or raw.get("schema_version") != REPLAY_SCHEMA_VERSION:
            raise ReplayError(
                ERR_REPLAY_LOAD_FAILED,
                "失败回放记录格式或版本不兼容",
                next_action="检查 .xsgent/failure-replay.json",
            )
        try:
            return ReplayBook.model_validate(raw)
        except Exception as exc:
            raise ReplayError(
                ERR_REPLAY_LOAD_FAILED,
                f"失败回放记录无法解析：{exc}",
                next_action="检查 .xsgent/failure-replay.json",
            ) from exc

    def _save(self, book: ReplayBook) -> None:
        repo = open_repo(self.root, allow_shadow=False)
        if repo is not None:
            ensure_excluded(repo, "/.xsgent/")
        atomic_write_json(self.path, book.model_dump(mode="json"))

    def record_failure(
        self,
        sample: FailureSample,
        *,
        evidence: Sequence[str] = (),
        excluded_hypotheses: Sequence[str] = (),
        remaining_budget: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> ReplayDecision:
        """记录一次失败出现并做重复失败熔断判断。

        首次记录允许继续；同一失败特征再次出现且没有新证据时暂停自动重试；提供新的
        证据键后解除暂停并允许继续。
        """
        if not sample.case.strip():
            raise ReplayError(ERR_REPLAY_INVALID, "失败样例缺少最小用例/命令 case")
        fingerprint = sample.signature.fingerprint()
        book = self._load()
        record = book.records.get(fingerprint)
        stamp = _iso(self._now(now))
        new_keys = [str(key) for key in evidence if str(key)]
        budget = dict(remaining_budget or {})

        if record is None:
            merged_excluded = list(
                dict.fromkeys([*sample.excluded_hypotheses, *[str(x) for x in excluded_hypotheses]])
            )
            record = FailureRecord(
                fingerprint=fingerprint,
                signature=sample.signature,
                occurrences=1,
                first_seen_at=stamp,
                last_seen_at=stamp,
                evidence_keys=list(dict.fromkeys(new_keys)),
                excluded_hypotheses=merged_excluded,
                sample=sample,
                paused=False,
            )
            book.records[fingerprint] = record
            self._save(book)
            return ReplayDecision(
                allowed=True,
                paused=False,
                action="proceed",
                reason="首次记录该失败特征，允许继续尝试",
                fingerprint=fingerprint,
                case=sample.case,
                occurrences=1,
                minimal_sample=record.sample or sample,
                excluded_hypotheses=list(record.excluded_hypotheses),
                remaining_budget=budget,
                next_action="修复后重放该失败样例",
            )

        record.occurrences += 1
        record.last_seen_at = stamp
        merged_excluded = list(
            dict.fromkeys(
                [
                    *record.excluded_hypotheses,
                    *sample.excluded_hypotheses,
                    *[str(x) for x in excluded_hypotheses],
                ]
            )
        )
        record.excluded_hypotheses = merged_excluded
        novel = [key for key in new_keys if key not in record.evidence_keys]
        record.evidence_keys = list(dict.fromkeys([*record.evidence_keys, *new_keys]))
        sample.excluded_hypotheses = merged_excluded
        if novel:
            record.paused = False
            record.sample = sample
            book.records[fingerprint] = record
            self._save(book)
            return ReplayDecision(
                allowed=True,
                paused=False,
                action="proceed",
                reason="出现新证据（" + "、".join(novel) + "），解除暂停并允许继续重试",
                fingerprint=fingerprint,
                case=sample.case,
                occurrences=record.occurrences,
                minimal_sample=record.sample or sample,
                excluded_hypotheses=list(record.excluded_hypotheses),
                remaining_budget=budget,
                next_action="依据新证据调整修复方案后重放",
            )
        record.paused = True
        record.sample = record.sample or sample
        book.records[fingerprint] = record
        self._save(book)
        return ReplayDecision(
            allowed=False,
            paused=True,
            action="pause_retry",
            reason=("相同失败重复出现且未产生新证据：暂停自动重试，等待新证据或人工决定"),
            fingerprint=fingerprint,
            case=sample.case,
            occurrences=record.occurrences,
            minimal_sample=record.sample or sample,
            excluded_hypotheses=list(record.excluded_hypotheses),
            remaining_budget=budget,
            next_action="提供新证据（新日志/新假设/排除结论）后再继续重试",
        )

    async def replay(
        self,
        sample: FailureSample,
        executor: Callable[[FailureSample], ReplayOutcome | Awaitable[ReplayOutcome]],
        *,
        evidence: Sequence[str] = (),
        excluded_hypotheses: Sequence[str] = (),
        remaining_budget: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> ReplayDecision:
        """回放失败样例：先比较失败特征，再进入重复失败熔断判断。"""
        raw = executor(sample)
        outcome = await raw if inspect.isawaitable(raw) else raw
        budget = dict(remaining_budget or {})
        if outcome.passed:
            observed = build_signature(
                sample.signature.case,
                exit_code=outcome.exit_code if outcome.exit_code is not None else 0,
                output=outcome.output,
                error_line=outcome.error_line,
                rule=outcome.rule,
            )
            record = self._load().records.get(sample.signature.fingerprint())
            return ReplayDecision(
                allowed=True,
                paused=False,
                action="not_reproduced",
                reason="回放未复现相同失败特征（可能已修复或环境变化），允许继续验证",
                fingerprint=sample.signature.fingerprint(),
                case=sample.case,
                occurrences=record.occurrences if record else 0,
                matched=False,
                observed_signature=observed,
                minimal_sample=sample,
                excluded_hypotheses=list(
                    record.excluded_hypotheses if record else sample.excluded_hypotheses
                ),
                remaining_budget=budget,
                next_action="运行完整验证确认修复",
            )
        observed = build_signature(
            sample.signature.case,
            exit_code=outcome.exit_code,
            output=outcome.output,
            error_line=outcome.error_line,
            rule=outcome.rule,
        )
        matched = observed.matches(sample.signature)
        if not matched:
            record = self._load().records.get(sample.signature.fingerprint())
            return ReplayDecision(
                allowed=True,
                paused=False,
                action="not_reproduced",
                reason="回放出现不同失败特征：原失败未按预期复现，需核对环境标识",
                fingerprint=sample.signature.fingerprint(),
                case=sample.case,
                occurrences=record.occurrences if record else 0,
                matched=False,
                observed_signature=observed,
                minimal_sample=sample,
                excluded_hypotheses=list(
                    record.excluded_hypotheses if record else sample.excluded_hypotheses
                ),
                remaining_budget=budget,
                next_action="核对失败样例的环境标识与命令，确认是否同一失败",
            )
        combined = list(evidence)
        if outcome.evidence_ref:
            combined.append(outcome.evidence_ref)
        decision = self.record_failure(
            sample,
            evidence=combined,
            excluded_hypotheses=excluded_hypotheses,
            remaining_budget=budget,
            now=now,
        )
        decision.matched = True
        decision.observed_signature = observed
        return decision


# ---------------------------------------------------------------------------
# 外部操作日志与核对
# ---------------------------------------------------------------------------


class ExternalOperation(BaseModel):
    """外部操作日志条目（发布、通知、数据库写入等）。"""

    operation_id: str
    kind: str
    target: str = ""
    description: str = ""
    idempotent: bool = False
    dedupe_key: str | None = None
    status: Literal["unconfirmed", "confirmed", "not_applied", "unknown"] = "unconfirmed"
    issued_at: str
    updated_at: str
    attempts: int = 1
    last_query_state: str | None = None
    confirmation_ref: str | None = None

    @property
    def has_reliable_dedupe(self) -> bool:
        """是否具有可靠的去重机制（显式去重键非空）。"""
        return bool(self.dedupe_key and self.dedupe_key.strip())

    @property
    def can_auto_replay(self) -> bool:
        """是否可自动重放：可证明幂等或有可靠去重机制。"""
        return self.idempotent or self.has_reliable_dedupe


class ExternalOpBook(BaseModel):
    schema_version: int = EXTERNAL_OPS_SCHEMA_VERSION
    operations: dict[str, ExternalOperation] = Field(default_factory=dict)


ExternalQueryState = Literal["applied", "not_applied", "unknown"]
ExternalQueryFn = Callable[[ExternalOperation], ExternalQueryState | str]


class ExternalOpDecision(BaseModel):
    """外部操作状态核对结论。"""

    ok: bool = True
    operation_id: str
    query_state: ExternalQueryState
    action: Literal[
        "already_confirmed",
        "confirmed_no_replay",
        "replay_allowed",
        "no_auto_replay",
        "stop_replay_report_uncertainty",
    ]
    allowed_replay: bool
    uncertain: bool
    reason: str
    operation: ExternalOperation
    next_action: str = ""


def _normalize_query_state(raw: ExternalQueryState | str | None) -> ExternalQueryState:
    if raw in (None, ""):
        return "unknown"
    text = str(raw).strip().lower()
    if text in {"applied", "confirmed", "done", "succeeded", "success", "exists"}:
        return "applied"
    if text in {"not_applied", "absent", "missing", "not_found", "not_confirmed", "failed"}:
        return "not_applied"
    return "unknown"


class ExternalOperationManager:
    """外部操作日志：记录发出、确认，并在未确认时查询状态决定是否可重放。"""

    def __init__(
        self,
        root: Path,
        *,
        clock: Clock | None = None,
        path: Path | None = None,
    ) -> None:
        self.root = root.resolve()
        self.clock: Clock = clock or _utc_now
        self.path = path or (self.root / EXTERNAL_OPS_RELATIVE_PATH)

    def _now(self, now: datetime | None = None) -> datetime:
        return (now or self.clock()).astimezone(UTC)

    def _load(self) -> ExternalOpBook:
        if not self.path.is_file():
            return ExternalOpBook()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ReplayError(
                ERR_EXTERNAL_LOAD_FAILED,
                f"外部操作日志损坏或无法读取：{self.path}",
                next_action="检查 .xsgent/external-operations.json",
            ) from exc
        if not isinstance(raw, dict) or raw.get("schema_version") != EXTERNAL_OPS_SCHEMA_VERSION:
            raise ReplayError(
                ERR_EXTERNAL_LOAD_FAILED,
                "外部操作日志格式或版本不兼容",
                next_action="检查 .xsgent/external-operations.json",
            )
        try:
            return ExternalOpBook.model_validate(raw)
        except Exception as exc:
            raise ReplayError(
                ERR_EXTERNAL_LOAD_FAILED,
                f"外部操作日志无法解析：{exc}",
                next_action="检查 .xsgent/external-operations.json",
            ) from exc

    def _save(self, book: ExternalOpBook) -> None:
        repo = open_repo(self.root, allow_shadow=False)
        if repo is not None:
            ensure_excluded(repo, "/.xsgent/")
        atomic_write_json(self.path, book.model_dump(mode="json"))

    def _next_id(self, book: ExternalOpBook) -> str:
        index = 1
        while f"op-{index:04d}" in book.operations:
            index += 1
        return f"op-{index:04d}"

    def record_issued(
        self,
        kind: str,
        target: str = "",
        *,
        operation_id: str | None = None,
        description: str = "",
        idempotent: bool = False,
        dedupe_key: str | None = None,
        now: datetime | None = None,
    ) -> ExternalOperation:
        """记录一个已发出但尚未收到确认的外部操作。"""
        kind = kind.strip()
        if not kind:
            raise ReplayError(ERR_EXTERNAL_INVALID, "外部操作缺少 kind")
        book = self._load()
        op_id = operation_id or self._next_id(book)
        stamp = _iso(self._now(now))
        op = ExternalOperation(
            operation_id=op_id,
            kind=kind,
            target=target.strip(),
            description=description,
            idempotent=idempotent,
            dedupe_key=dedupe_key,
            status="unconfirmed",
            issued_at=stamp,
            updated_at=stamp,
        )
        book.operations[op_id] = op
        self._save(book)
        return op

    def confirm(
        self,
        operation_id: str,
        *,
        confirmation_ref: str | None = None,
        now: datetime | None = None,
    ) -> ExternalOperation:
        """记录外部操作已收到确认。"""
        book = self._load()
        op = book.operations.get(operation_id)
        if op is None:
            raise ReplayError(
                ERR_EXTERNAL_NOT_FOUND,
                f"外部操作不存在：{operation_id}",
                next_action="先记录操作发出",
            )
        op.status = "confirmed"
        op.confirmation_ref = confirmation_ref
        op.updated_at = _iso(self._now(now))
        book.operations[operation_id] = op
        self._save(book)
        return op

    def check(
        self,
        operation_id: str,
        query: ExternalQueryFn | None = None,
        *,
        now: datetime | None = None,
    ) -> ExternalOpDecision:
        """查询未确认外部操作的实际状态，并决定是否允许自动重放。"""
        book = self._load()
        op = book.operations.get(operation_id)
        if op is None:
            raise ReplayError(
                ERR_EXTERNAL_NOT_FOUND,
                f"外部操作不存在：{operation_id}",
                next_action="先记录操作发出",
            )
        if op.status == "confirmed":
            return ExternalOpDecision(
                operation_id=op.operation_id,
                query_state="applied",
                action="already_confirmed",
                allowed_replay=False,
                uncertain=False,
                reason="操作已确认生效，禁止重复执行",
                operation=op,
                next_action="无需重放，继续后续流程",
            )
        state: ExternalQueryState = "unknown"
        if query is not None:
            try:
                state = _normalize_query_state(query(op))
            except Exception:
                state = "unknown"
        stamp = _iso(self._now(now))
        op.updated_at = stamp
        op.last_query_state = state
        if state == "applied":
            op.status = "confirmed"
            book.operations[operation_id] = op
            self._save(book)
            return ExternalOpDecision(
                operation_id=op.operation_id,
                query_state=state,
                action="confirmed_no_replay",
                allowed_replay=False,
                uncertain=False,
                reason="查询确认操作已生效，不重放",
                operation=op,
                next_action="记录确认并继续后续流程",
            )
        if state == "not_applied":
            op.status = "not_applied"
            book.operations[operation_id] = op
            self._save(book)
            if op.can_auto_replay:
                basis = "可证明幂等" if op.idempotent else f"可靠去重（{op.dedupe_key}）"
                return ExternalOpDecision(
                    operation_id=op.operation_id,
                    query_state=state,
                    action="replay_allowed",
                    allowed_replay=True,
                    uncertain=False,
                    reason=f"查询确认操作尚未生效，且操作{basis}，可安全重放",
                    operation=op,
                    next_action="按原幂等键安全重放",
                )
            return ExternalOpDecision(
                operation_id=op.operation_id,
                query_state=state,
                action="no_auto_replay",
                allowed_replay=False,
                uncertain=False,
                reason="操作尚未生效，但该操作非幂等且无可靠去重机制，不得自动重放",
                operation=op,
                next_action="交给用户或人工决定是否重新执行",
            )
        op.status = "unknown"
        book.operations[operation_id] = op
        self._save(book)
        return ExternalOpDecision(
            operation_id=op.operation_id,
            query_state="unknown",
            action="stop_replay_report_uncertainty",
            allowed_replay=False,
            uncertain=True,
            reason="无法确认外部操作实际状态：停止重放并报告不确定性",
            operation=op,
            next_action="人工核对外部系统状态后再决定是否重试",
        )

    def status(self, operation_id: str | None = None) -> dict[str, Any]:
        """查询外部操作日志。"""
        book = self._load()
        if operation_id is not None:
            op = book.operations.get(operation_id)
            ops = {operation_id: op.model_dump(mode="json")} if op else {}
        else:
            ops = {
                key: value.model_dump(mode="json") for key, value in sorted(book.operations.items())
            }
        return {"path": str(self.path), "operations": ops}
