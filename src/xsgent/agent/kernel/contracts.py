"""xStreamGent 七大内核子系统的接口契约与不可变值对象。

遵循 ``docs/architecture/kernel-contract.md``：
- 仅依赖标准库与纯数据结构，严禁反向依赖 ``loop.py``、``web/``、``cli/``。
- 各子系统通过此处的 Protocol 与值对象协作，保证状态归属唯一。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class FileStamp:
    """文件一致性戳记（mtime_ns + size，可选内容摘要）。"""

    mtime_ns: int
    size: int
    digest: str | None = None

    def as_pair(self) -> tuple[int, int]:
        return (self.mtime_ns, self.size)


@dataclass(frozen=True)
class ReadRequest:
    """一次可参与页缓存去重的读取请求。"""

    resolved_path: str
    offset: int = 1
    limit: int | None = None
    column: int = 1


@dataclass(frozen=True)
class CacheHit:
    """页缓存命中结果。"""

    call_id: str
    is_subrange: bool = False


@dataclass(frozen=True)
class AssembledContext:
    """ContextPipeline 单次组装出的请求消息与裁剪统计。"""

    messages: list[Any]
    dropped_turns: int = 0
    shortened_tool_messages: int = 0
    dropped_messages: int = 0
    rolling_compacted_tools: int = 0
    compacted_tool_call_ids: tuple[str, ...] = ()
    dropped_images: int = 0

    @property
    def hard_trimmed(self) -> bool:
        hard_shortened = max(0, self.shortened_tool_messages - self.rolling_compacted_tools)
        return bool(self.dropped_turns or hard_shortened or self.dropped_messages)

    @property
    def was_trimmed(self) -> bool:
        return bool(self.hard_trimmed or self.rolling_compacted_tools)


@dataclass(frozen=True)
class StepSignals:
    """单步调度时输入给 BudgetController 的轻量信号。"""

    phase: str
    step: int = 0
    has_new_error: bool = False
    consecutive_errors: int = 0
    constraints_complex: bool = False
    last_tool_names: tuple[str, ...] = ()
    prompt_chars: int = 0


@dataclass(frozen=True)
class EffortDecision:
    """双向自适应思考强度决策。"""

    chosen_effort: str | None
    base_effort: str | None
    direction: str  # "up" | "down" | "hold"
    reason: str
    trigger: str | None = None


@runtime_checkable
class WorkspaceVFSProtocol(Protocol):
    """子系统 3：工作区文件状态与页缓存权威接口。"""

    def lookup_read_cache(
        self,
        req: ReadRequest,
        stamp: FileStamp,
        *,
        is_result_live: Any,
    ) -> CacheHit | None: ...

    def record_read_cache(
        self,
        req: ReadRequest,
        stamp: FileStamp,
        call_id: str,
    ) -> None: ...

    def invalidate_paths(self, paths: Iterable[Path | str]) -> None: ...

    def evict_call_ids(self, call_ids: Iterable[str]) -> None: ...

    def clear_read_cache(self) -> None: ...


@runtime_checkable
class ContextPipelineProtocol(Protocol):
    """子系统 2：上下文组装、滚动压缩与视觉降级管线。"""

    def assemble(
        self,
        system_prompt: str,
        history: list[Any],
        *,
        max_tokens: int,
        supports_vision: bool | None = None,
        model_name: str = "",
    ) -> AssembledContext: ...


@runtime_checkable
class BudgetControllerProtocol(Protocol):
    """子系统 1（预算侧）：双向思考调频与子代理超时收口。"""

    def select_effort(
        self,
        base_effort: str | None,
        signals: StepSignals,
    ) -> EffortDecision: ...


@runtime_checkable
class ToolRuntimeProtocol(Protocol):
    """子系统 4：工具调度总线。"""

    async def execute(self, name: str, arguments: str, **kwargs: Any) -> str: ...


@runtime_checkable
class SecurityGateProtocol(Protocol):
    """子系统 5：沙箱与权限审批边界。"""

    async def request(self, request: Any, *, ignore_memory: bool = False) -> Any: ...


@runtime_checkable
class ModelTransportProtocol(Protocol):
    """子系统 6：LLM 传输层抽象。"""

    def stream_turn(self, messages: list[Any], tools: list[Any] | None = None) -> Any: ...


@runtime_checkable
class KernelProbeProtocol(Protocol):
    """子系统 7：内核只读探针接口。"""

    def record_telemetry(self, event_type: str, payload: Mapping[str, Any]) -> None: ...
