"""xStreamGent 进程内模块化内核组件。

遵循 ``docs/architecture/kernel-contract.md`` 的单向依赖红线：
严禁导入 ``xsgent.agent.loop``、``xsgent.web`` 或 ``xsgent.cli``。
"""

from __future__ import annotations

from xsgent.agent.kernel.budget import BudgetController
from xsgent.agent.kernel.context_pipeline import ContextPipeline
from xsgent.agent.kernel.contracts import (
    AssembledContext,
    BudgetPolicyProtocol,
    CacheHit,
    EffortDecision,
    FileStamp,
    ModelTransportProtocol,
    ReadRequest,
    ReadVisibility,
    StepSignals,
    ToolDriverProtocol,
    ToolResult,
)
from xsgent.agent.kernel.security import RuleEvaluation, SecurityGate
from xsgent.agent.kernel.tool_runtime import ToolRuntime
from xsgent.agent.kernel.workspace_state import WorkspaceState

__all__ = [
    "AssembledContext",
    "BudgetController",
    "BudgetPolicyProtocol",
    "CacheHit",
    "ContextPipeline",
    "EffortDecision",
    "FileStamp",
    "ModelTransportProtocol",
    "ReadRequest",
    "ReadVisibility",
    "RuleEvaluation",
    "SecurityGate",
    "StepSignals",
    "ToolDriverProtocol",
    "ToolResult",
    "ToolRuntime",
    "WorkspaceState",
]
