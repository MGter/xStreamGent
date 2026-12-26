"""工具执行前的 waterfall 门控管线（设计 0001 阶段 3，事件 ``tools/pre-execute``）。

工具管线把“执行前策略检查”做成可组合的 waterfall（瀑布）钩子链：

- 每个钩子收到 :class:`ToolGateRequest` 和一个 ``call_next`` 回调；
- 钩子可以调用 ``await call_next()`` 把决定权交给后续钩子，也可以直接返回
  :class:`ToolGateOutcome` 短路整条链；
- 链尾默认返回 ``allow``（``source="pipeline"``），空管道同样返回 ``allow``；
- 钩子抛出 ``asyncio.CancelledError`` 必须原样向上传播；抛出其他异常按
  **fail-closed** 返回 ``deny``，不会继续后续钩子，也不会擅自放行。

决定语义（``allow`` / ``ask`` / ``deny`` / ``cancel``）：

- ``deny`` 优先于审批：一旦上游或下游任一钩子给出 ``deny``，调用方必须拒绝执行，
  不进入审批流程；审批记忆（allowed-session 规则）不能绕过 ``ask`` 或 ``deny``；
- ``ask`` 表示交给审批服务询问使用者（即使命中审批记忆也不能绕过逐次确认语义，
  由调用方决定是否使用 ``ignore_memory``）；
- ``cancel`` 表示本次调用被取消，不执行；
- ``allow`` 只表示“执行前门控没有反对”，仍由后续的权限/审批/沙箱逻辑处理。

本模块只包含纯逻辑，不依赖 I/O 或 Agent 循环，便于单测与其他入口复用。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from xsgent.agent.permissions import PermissionState, SandboxMode


class ToolGateDecision(StrEnum):
    """一次 ``tools/pre-execute`` 门控的封闭决定枚举。"""

    ALLOW = "allow"  # 放行，交给后续执行链
    ASK = "ask"  # 需要审批服务询问使用者
    DENY = "deny"  # 拒绝执行，不进入审批
    CANCEL = "cancel"  # 本次调用被取消，不执行


@dataclass(frozen=True)
class ToolGateRequest:
    """一次工具调用进入门控管线时的只读上下文。"""

    session_id: str
    tool_name: str
    call_id: str | None
    permission: PermissionState  # 会话当前有效权限状态（两条轴）
    effective_mode: SandboxMode  # 本次调用计划使用的模式（已包含已批准升权目标）
    agent: str = "main"  # 预留子代理身份
    arguments: str = "{}"  # 原始 JSON 参数文本（不可信，来自模型）
    escalation_target: SandboxMode | None = None  # 本次调用申请的升权目标（无则 None）
    tool_source: str = "builtin"  # 工具来源：builtin / mcp / plugin 等
    read_only: bool = False  # 只读、无副作用工具：评审器可确定性短路
    # 设计 0025 的作用域写授权预留位：当前没有调用方填充，保持默认空元组；
    # 未来由 scoped write grant 填充，供评审器与沙箱策略判断授权范围。
    requested_writable_roots: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolGateOutcome:
    """门控管线返回的决定与展示/审计辅助信息。"""

    decision: ToolGateDecision
    source: str = "pipeline"
    reason: str | None = None
    display_reason: str | None = None
    verdict: str | None = None  # 自动评审的 low / medium / high
    model: str | None = None
    latency_ms: int = 0
    error: str | None = None


class ToolGateNext(Protocol):
    """链上“调用下一个钩子（或链尾默认放行）”的回调协议。"""

    async def __call__(self) -> ToolGateOutcome: ...


class ToolGateHook(Protocol):
    """``tools/pre-execute`` 钩子协议：可短路，也可 ``await call_next()`` 继续。"""

    name: str

    async def __call__(
        self, request: ToolGateRequest, call_next: ToolGateNext
    ) -> ToolGateOutcome: ...


class ToolPipeline:
    """按注册顺序包装钩子的 waterfall 门控管线。

    第一个注册的钩子最先调用；每个钩子拿到 ``call_next``，由它负责调用后续链。
    链尾默认返回 ``ToolGateOutcome(decision=ToolGateDecision.ALLOW, source="pipeline")``。
    任何钩子抛出的非取消异常都会在该钩子的调用边界被捕获并转换为 fail-closed 的
    ``DENY``，终止后续链。
    """

    def __init__(self, hooks: Sequence[ToolGateHook] = ()) -> None:
        self._hooks = tuple(hooks)

    @property
    def hooks(self) -> tuple[ToolGateHook, ...]:
        """按注册顺序返回当前钩子（只读副本）。"""
        return self._hooks

    async def pre_execute(self, request: ToolGateRequest) -> ToolGateOutcome:
        """依次执行 ``tools/pre-execute`` 钩子，返回最终门控决定。"""
        hooks = self._hooks

        async def dispatch(index: int) -> ToolGateOutcome:
            if index >= len(hooks):
                return ToolGateOutcome(decision=ToolGateDecision.ALLOW, source="pipeline")
            hook = hooks[index]

            async def call_next() -> ToolGateOutcome:
                return await dispatch(index + 1)

            try:
                return await hook(request, call_next)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 钩子异常 fail-closed：拒绝本次调用，且不继续后续钩子
                return ToolGateOutcome(
                    decision=ToolGateDecision.DENY,
                    source=hook.name,
                    reason=f"钩子 {hook.name} 执行异常：{exc}",
                )

        return await dispatch(0)


def gate_denied_message(tool_name: str, outcome: ToolGateOutcome) -> str:
    """把门控拒绝结果转成统一的、面向模型的中文错误文本。

    调用方（Agent 循环）在 ``deny`` / ``cancel`` 时直接使用该文本作为工具结果，
    明确要求模型停止并解释，不要绕路重试。
    """
    if outcome.decision is ToolGateDecision.DENY:
        if outcome.error:
            return (
                f"错误：自动评审不可用，已按 fail-closed 拒绝 {tool_name}"
                f"（{outcome.reason or outcome.error}）。请停止并解释，不要绕路重试。"
            )
        return (
            f"错误：自动评审拒绝执行（verdict={outcome.verdict or 'high'}），"
            f"{tool_name} 没有执行：{outcome.reason or '未说明理由'}。"
            "请停止并解释，不要绕路重试。"
        )
    if outcome.decision is ToolGateDecision.CANCEL:
        return (
            f"错误：自动评审取消了 {tool_name} 的执行（{outcome.reason or '未说明理由'}），"
            "没有执行。请停止并解释，不要绕路重试。"
        )
    return f"错误：{tool_name} 没有执行（{outcome.decision.value}）。请停止并解释，不要绕路重试。"
