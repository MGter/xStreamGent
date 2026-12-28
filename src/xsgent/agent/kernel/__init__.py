"""xStreamGent 内核子系统契约与核心机制实现。

本包遵循 ``docs/architecture/kernel-contract.md`` 定义的单向依赖红线：
严禁导入 ``xsgent.agent.loop``、``xsgent.web`` 或 ``xsgent.cli``。
"""

from __future__ import annotations

from xsgent.agent.kernel.contracts import (
    AssembledContext,
    BudgetControllerProtocol,
    CacheHit,
    ContextPipelineProtocol,
    EffortDecision,
    FileStamp,
    KernelProbeProtocol,
    ModelTransportProtocol,
    ReadRequest,
    SecurityGateProtocol,
    StepSignals,
    ToolRuntimeProtocol,
    WorkspaceVFSProtocol,
)

__all__ = [
    "AssembledContext",
    "BudgetControllerProtocol",
    "CacheHit",
    "ContextPipelineProtocol",
    "EffortDecision",
    "FileStamp",
    "KernelProbeProtocol",
    "ModelTransportProtocol",
    "ReadRequest",
    "SecurityGateProtocol",
    "StepSignals",
    "ToolRuntimeProtocol",
    "WorkspaceVFSProtocol",
]
