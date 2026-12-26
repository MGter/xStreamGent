"""记录与回放：外部服务响应的脱敏录制、按请求序列回放与故障注入（设计 0024 §5 表第 6 行）。

- **录制**：把外部服务响应序列（可注入 ``transport`` 或直接提供样本）经 ``output_filter.redact``
  与敏感 header 名单**脱敏**后保存，记录环境标识、请求指纹与脱敏后的请求预览；不保存真实
  凭据、Authorization/Cookie 等敏感 header。
- **回放**：按同一请求序列校验请求指纹并重放录制响应；指纹不匹配或请求数量不一致时明确报错，
  绝不静默返回错误响应。支持按序注入故障序列（``timeout`` / ``server_error``(5xx) /
  ``disconnect`` / ``out_of_order``）。
- **真实环境差异提示**：可比较录制环境与当前环境，或传入 ``live_transport`` 采集真实响应并列出
  差异；差异的业务含义（预期变化/回归/环境漂移）留给模型判断，本模块不宣布正确性。
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from xsgent.agent.output_filter import redact
from xsgent.agent.worktrees import atomic_write_json

RECORDING_SCHEMA_VERSION = 1
ERR_RECORD_INVALID = "RECORD_INVALID"
ERR_RECORD_LOAD_FAILED = "RECORD_LOAD_FAILED"
ERR_RECORD_TRANSPORT_FAILED = "RECORD_TRANSPORT_FAILED"
ERR_REPLAY_FINGERPRINT_MISMATCH = "RECORD_REPLAY_FINGERPRINT_MISMATCH"
ERR_REPLAY_SEQUENCE_MISMATCH = "RECORD_REPLAY_SEQUENCE_MISMATCH"
ERR_REPLAY_TRANSPORT_FAILED = "RECORD_REPLAY_LIVE_FAILED"

Transport = Callable[["RecordedRequest"], "ServiceResponse | Awaitable[ServiceResponse]"]
FaultKind = Literal["ok", "timeout", "server_error", "disconnect", "out_of_order"]

_SENSITIVE_HEADER_HINTS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "token",
    "secret",
    "password",
    "api-key",
    "api_key",
    "apikey",
    "credential",
)
_REPLAY_NOTE = (
    "回放结果仅代表录制时脱敏保存的响应；真实环境与回放之间的差异"
    "（服务版本、数据、网络或注入故障）请由模型结合现场判断，本工具不判定业务正确性。"
)
_LIVE_DIFF_NOTE = (
    "检测到真实环境响应与录制响应存在差异；差异是否属于预期变化、数据漂移还是回归，"
    "请由模型结合需求判断。"
)


class RecordingError(Exception):
    """录制/回放错误：带稳定错误码与恢复建议。"""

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
        """导出结构化错误信息。"""
        return {
            "ok": False,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
            "data": self.data,
        }


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _is_sensitive_key(name: str) -> bool:
    lowered = name.strip().lower()
    return any(hint in lowered for hint in _SENSITIVE_HEADER_HINTS)


def redact_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """脱敏 headers：敏感 header 名直接替换为 ``***``，其余值再过 ``redact``。"""
    result: dict[str, str] = {}
    for raw_key, raw_value in (headers or {}).items():
        key = str(raw_key)
        if _is_sensitive_key(key):
            result[key] = "***"
        else:
            result[key] = redact(str(raw_value))
    return result


def redact_environment(environment: Mapping[str, Any] | None) -> dict[str, str]:
    """脱敏环境标识：敏感键整体替换，其余值过 ``redact``。"""
    result: dict[str, str] = {}
    for raw_key, raw_value in (environment or {}).items():
        key = str(raw_key)
        if _is_sensitive_key(key):
            result[key] = "***"
        else:
            result[key] = redact(str(raw_value))
    return result


class RecordedRequest(BaseModel):
    """一次外部请求（录制时传入，存储前会脱敏）。"""

    method: str = Field(default="GET", description="HTTP 方法，如 GET/POST。")
    url: str = Field(description="请求 URL。")
    headers: dict[str, str] = Field(default_factory=dict, description="请求 headers。")
    body: str = Field(default="", description="请求体文本。")

    def redacted(self) -> RecordedRequest:
        """返回脱敏后的请求副本。"""
        return RecordedRequest(
            method=self.method.upper(),
            url=redact(self.url),
            headers=redact_headers(self.headers),
            body=redact(self.body),
        )

    def fingerprint(self) -> str:
        """请求指纹：基于脱敏后的 method/url/headers/body 的规范化哈希。"""
        clean = self.redacted()
        payload = {
            "method": clean.method.upper(),
            "url": clean.url,
            "headers": {key.lower(): value for key, value in sorted(clean.headers.items())},
            "body": clean.body,
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ServiceResponse(BaseModel):
    """外部服务的响应样本。"""

    status_code: int = Field(description="HTTP 状态码。")
    headers: dict[str, str] = Field(default_factory=dict, description="响应 headers。")
    body: str = Field(default="", description="响应体文本。")

    def redacted(self) -> ServiceResponse:
        """返回脱敏后的响应副本。"""
        return ServiceResponse(
            status_code=self.status_code,
            headers=redact_headers(self.headers),
            body=redact(self.body),
        )


class RecordedExchange(BaseModel):
    """录制的一次请求-响应交换（全部脱敏）。"""

    index: int
    request_fingerprint: str
    request_preview: dict[str, Any] = Field(default_factory=dict)
    response: ServiceResponse


class Recording(BaseModel):
    """一次录制结果，可保存为 JSON 并回放。"""

    schema_version: int = RECORDING_SCHEMA_VERSION
    recording_id: str
    environment: dict[str, str] = Field(default_factory=dict)
    created_at: str = ""
    exchanges: list[RecordedExchange] = Field(default_factory=list)

    def save(self, path: Path) -> Path:
        """原子保存录制 JSON。"""
        try:
            atomic_write_json(path, self.model_dump(mode="json"))
        except OSError as exc:
            raise RecordingError(
                ERR_RECORD_INVALID,
                f"保存录制文件失败：{exc}",
                next_action="检查目标路径是否可写",
            ) from exc
        return path

    @classmethod
    def load(cls, path: Path) -> Recording:
        """从 JSON 读取录制；格式错误明确报错。"""
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RecordingError(
                ERR_RECORD_LOAD_FAILED,
                f"读取录制文件失败：{exc}",
                next_action="确认录制文件存在且为合法 JSON",
            ) from exc
        try:
            recording = cls.model_validate(raw)
        except ValidationError as exc:
            raise RecordingError(
                ERR_RECORD_LOAD_FAILED,
                f"录制文件格式不合法：{exc}",
                next_action="重新录制或使用符合 schema 的录制文件",
            ) from exc
        if recording.schema_version != RECORDING_SCHEMA_VERSION:
            raise RecordingError(
                ERR_RECORD_LOAD_FAILED,
                f"不支持的录制 schema_version：{recording.schema_version}",
                next_action=f"使用 schema_version={RECORDING_SCHEMA_VERSION} 的录制文件",
            )
        return recording


class Recorder:
    """调用 transport（或直接使用样本）并脱敏保存响应序列。"""

    def __init__(
        self,
        *,
        environment: Mapping[str, Any] | None = None,
        recording_id: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.environment = redact_environment(environment)
        self.recording_id = recording_id
        self.clock = clock or _utc_now

    def build(
        self,
        requests: Sequence[RecordedRequest],
        responses: Sequence[ServiceResponse],
    ) -> Recording:
        """由请求与响应样本直接构造脱敏录制。"""
        if len(requests) != len(responses):
            raise RecordingError(
                ERR_RECORD_INVALID,
                f"请求数量（{len(requests)}）与响应数量（{len(responses)}）不一致",
                next_action="为每个请求提供一一对应的响应样本",
            )
        exchanges: list[RecordedExchange] = []
        for index, (request, response) in enumerate(zip(requests, responses, strict=True)):
            clean_request = request.redacted()
            exchanges.append(
                RecordedExchange(
                    index=index,
                    request_fingerprint=request.fingerprint(),
                    request_preview=clean_request.model_dump(mode="json"),
                    response=response.redacted(),
                )
            )
        return Recording(
            recording_id=self.recording_id or f"rec-{_utc_now().strftime('%Y%m%d%H%M%S')}",
            environment=dict(self.environment),
            created_at=_iso(self.clock()),
            exchanges=exchanges,
        )

    async def record(
        self,
        requests: Sequence[RecordedRequest],
        transport: Transport,
    ) -> Recording:
        """按顺序调用 transport 采集每个响应并脱敏构造录制。"""
        responses: list[ServiceResponse] = []
        for index, request in enumerate(requests):
            try:
                raw = transport(request)
                if inspect.isawaitable(raw):
                    raw = await raw
            except Exception as exc:
                raise RecordingError(
                    ERR_RECORD_TRANSPORT_FAILED,
                    f"第 {index} 个请求采集响应失败：{exc}",
                    next_action="检查外部服务与 transport 后重新录制",
                ) from exc
            if not isinstance(raw, ServiceResponse):
                raise RecordingError(
                    ERR_RECORD_TRANSPORT_FAILED,
                    f"第 {index} 个请求的 transport 必须返回 ServiceResponse",
                )
            responses.append(raw)
        return self.build(requests, responses)


class FaultSpec(BaseModel):
    """回放故障注入项；``ok`` 表示该次正常回放。"""

    kind: FaultKind = "ok"
    status_code: int = Field(
        default=503, ge=500, le=599, description="server_error 使用的 5xx 码。"
    )
    detail: str = Field(default="", description="可选说明。")


class ReplayExchange(BaseModel):
    """一次回放的结果。"""

    index: int
    request_fingerprint: str
    fault: FaultKind = "ok"
    simulated: bool = False
    status_code: int | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = ""
    timed_out: bool = False
    disconnected: bool = False
    out_of_order: bool = False
    response_source_index: int | None = None
    matches_recorded: bool = True
    detail: str = ""
    live_status_code: int | None = None
    live_body_excerpt: str = ""
    live_error: str = ""


class EnvironmentDiff(BaseModel):
    """录制环境与当前环境的一项差异。"""

    key: str
    recorded: str | None = None
    current: str | None = None


class ReplayReport(BaseModel):
    """回放报告：逐条结果、故障序列、环境/真实响应差异与提示。"""

    recording_id: str
    environment: dict[str, str] = Field(default_factory=dict)
    environment_matches: bool | None = None
    environment_diff: list[EnvironmentDiff] = Field(default_factory=list)
    exchanges: list[ReplayExchange] = Field(default_factory=list)
    faults_applied: list[str] = Field(default_factory=list)
    live_differences: int = 0
    notes: list[str] = Field(default_factory=list)


class Replayer:
    """按请求序列校验指纹并回放录制响应，支持故障注入与真实环境差异提示。"""

    def __init__(self, recording: Recording) -> None:
        self.recording = recording

    def _normalize_faults(
        self, faults: Sequence[FaultKind | FaultSpec | None]
    ) -> list[FaultSpec]:
        normalized: list[FaultSpec] = []
        for item in faults:
            if item is None:
                normalized.append(FaultSpec(kind="ok"))
            elif isinstance(item, FaultSpec):
                normalized.append(item)
            elif isinstance(item, str):
                try:
                    normalized.append(FaultSpec(kind=item))  # type: ignore[arg-type]
                except ValidationError as exc:
                    raise RecordingError(
                        ERR_RECORD_INVALID, f"不支持的故障类型：{item!r}"
                    ) from exc
            else:
                raise RecordingError(ERR_RECORD_INVALID, f"不支持的故障项：{item!r}")
        return normalized

    async def replay(
        self,
        requests: Sequence[RecordedRequest] | None = None,
        *,
        faults: Sequence[FaultKind | FaultSpec | None] = (),
        environment: Mapping[str, Any] | None = None,
        live_transport: Transport | None = None,
    ) -> ReplayReport:
        """按序列重放；指纹/序列不匹配或实时采集失败时抛结构化错误。"""
        recording = self.recording
        if requests is None:
            requests = [
                RecordedRequest.model_validate(exchange.request_preview)
                for exchange in recording.exchanges
            ]
        if len(requests) != len(recording.exchanges):
            raise RecordingError(
                ERR_REPLAY_SEQUENCE_MISMATCH,
                f"请求序列长度（{len(requests)}）与录制（{len(recording.exchanges)}）不一致",
                next_action="按录制顺序提供相同的请求序列",
                data={
                    "expected_count": len(recording.exchanges),
                    "actual_count": len(requests),
                },
            )
        normalized_faults = self._normalize_faults(faults)
        exchanges: list[ReplayExchange] = []
        faults_applied: list[str] = []
        live_differences = 0
        notes: list[str] = [_REPLAY_NOTE]

        for index, (request, recorded) in enumerate(
            zip(requests, recording.exchanges, strict=True)
        ):
            actual_fp = request.fingerprint()
            if actual_fp != recorded.request_fingerprint:
                raise RecordingError(
                    ERR_REPLAY_FINGERPRINT_MISMATCH,
                    f"第 {index} 个请求指纹与录制不匹配，拒绝回放",
                    next_action="确认请求序列（方法/URL/headers/body）与录制时一致，或重新录制",
                    data={
                        "index": index,
                        "expected_fingerprint": recorded.request_fingerprint,
                        "actual_fingerprint": actual_fp,
                        "request_preview": request.redacted().model_dump(mode="json"),
                    },
                )
            fault = normalized_faults[index] if index < len(normalized_faults) else FaultSpec()
            faults_applied.append(fault.kind)
            response = recorded.response
            item = ReplayExchange(
                index=index,
                request_fingerprint=actual_fp,
                fault=fault.kind,
                response_source_index=index,
            )
            if fault.kind == "ok":
                item.status_code = response.status_code
                item.headers = dict(response.headers)
                item.body = response.body
            elif fault.kind == "timeout":
                item.simulated = True
                item.timed_out = True
                item.matches_recorded = False
                item.detail = fault.detail or "模拟超时：请求未在时限内响应"
            elif fault.kind == "server_error":
                item.simulated = True
                item.status_code = fault.status_code
                item.matches_recorded = False
                item.body = f"模拟服务端错误（HTTP {fault.status_code}）"
                item.detail = fault.detail or "模拟 5xx 服务端故障"
            elif fault.kind == "disconnect":
                item.simulated = True
                item.disconnected = True
                item.matches_recorded = False
                item.detail = fault.detail or "模拟连接中断"
            else:  # out_of_order
                item.simulated = True
                item.out_of_order = True
                item.matches_recorded = False
                count = len(recording.exchanges)
                source_index = (index + 1) % count if count > 1 else index
                other = recording.exchanges[source_index].response
                item.response_source_index = source_index
                item.status_code = other.status_code
                item.headers = dict(other.headers)
                item.body = other.body
                item.detail = fault.detail or f"模拟乱序：返回第 {source_index} 条录制响应"
            if live_transport is not None:
                item.live_status_code, item.live_body_excerpt, item.live_error = (
                    await self._call_live(live_transport, request, index)
                )
                if item.live_error:
                    notes.append(f"第 {index} 个请求实时采集失败：{item.live_error}")
                elif (
                    item.live_status_code != recorded.response.status_code
                    or item.live_body_excerpt != recorded.response.body[:400]
                ):
                    live_differences += 1
            exchanges.append(item)

        environment_matches: bool | None = None
        environment_diff: list[EnvironmentDiff] = []
        if environment is not None:
            current_env = redact_environment(environment)
            keys = sorted(set(recording.environment) | set(current_env))
            for key in keys:
                old = recording.environment.get(key)
                new = current_env.get(key)
                if old != new:
                    environment_diff.append(EnvironmentDiff(key=key, recorded=old, current=new))
            environment_matches = not environment_diff
            if not environment_matches:
                notes.append(
                    "录制环境与当前环境存在差异（见 environment_diff）；"
                    "这些差异可能导致回放行为偏离真实环境，请由模型判断其影响。"
                )
        if live_differences:
            notes.append(_LIVE_DIFF_NOTE)
        return ReplayReport(
            recording_id=recording.recording_id,
            environment=dict(recording.environment),
            environment_matches=environment_matches,
            environment_diff=environment_diff,
            exchanges=exchanges,
            faults_applied=faults_applied,
            live_differences=live_differences,
            notes=notes,
        )

    async def _call_live(
        self,
        transport: Transport,
        request: RecordedRequest,
        index: int,
    ) -> tuple[int | None, str, str]:
        try:
            raw = transport(request)
            if inspect.isawaitable(raw):
                raw = await raw
            if not isinstance(raw, ServiceResponse):
                return None, "", f"第 {index} 个实时响应类型不合法（需要 ServiceResponse）"
            return raw.status_code, raw.body[:400], ""
        except Exception as exc:
            return None, "", f"实时 transport 异常：{exc}"


def parse_request(raw: Mapping[str, Any]) -> RecordedRequest:
    """从模型/工具输入构造请求，非法时给出 RecordingError。"""
    try:
        return RecordedRequest.model_validate(dict(raw))
    except ValidationError as exc:
        raise RecordingError(ERR_RECORD_INVALID, f"请求参数不合法：{exc}") from exc


def parse_response(raw: Mapping[str, Any]) -> ServiceResponse:
    """从模型/工具输入构造响应样本。"""
    try:
        return ServiceResponse.model_validate(dict(raw))
    except ValidationError as exc:
        raise RecordingError(ERR_RECORD_INVALID, f"响应样本不合法：{exc}") from exc
