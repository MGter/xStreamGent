"""Agent 展示层回调类型、空实现与绑定辅助（PR-1b，从 loop.py 归位）。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import StatusActivity, StatusPhase

OnText = Callable[[str], None]
# 推理模型思考过程的回调（只展示，不进入会话历史）
OnReasoning = Callable[[str], None]
# 工具调用开始时的回调（用于展示给用户）
OnToolCall = Callable[[ToolCall], None]
# 工具执行结束时的回调（用于展示结果）
OnToolResult = Callable[[ToolCall, str], None]
# 用量回调：参数是“本次调用的用量”和“会话累计用量”
OnUsage = Callable[[TokenUsage, TokenUsage], None]
# 通知回调：打印上下文裁剪等提示信息
OnNotice = Callable[[str], None]
# 状态回调：阶段变化或工具切换时通知展示层（detail 目前只放工具名）
OnStatus = Callable[[StatusPhase, str], None]
# 活动回调：细分活动种类 + 详情（文件名/关键词/命令开头等）
OnActivity = Callable[[StatusActivity, str], None]
# 本步开始回调：估算上行 token 与“是否估算值”标志
OnStepStart = Callable[[int, bool], None]
# 本步流式更新回调：已收到的下行 token 估算与“是否估算值”标志
OnStepUpdate = Callable[[int, bool], None]
# 本步用量回调：本次真实用量 + 本步耗时（秒），与 StepUsageRenderer.step_usage 一致
OnStepUsage = Callable[[TokenUsage, float], None]


def _ignore_text(text: str) -> None:
    """默认的文本回调：什么都不做。"""


def _ignore_reasoning(text: str) -> None:
    """默认的思考过程回调：什么都不做。"""


def _ignore_tool_call(call: ToolCall) -> None:
    """默认的工具调用回调：什么都不做。"""


def _ignore_tool_result(call: ToolCall, result: str) -> None:
    """默认的工具结果回调：什么都不做。"""


def _ignore_usage(turn_usage: TokenUsage, total_usage: TokenUsage) -> None:
    """默认的用量回调：什么都不做。"""


def _ignore_notice(message: str) -> None:
    """默认的通知回调：什么都不做。"""


def _ignore_status(phase: StatusPhase, detail: str) -> None:
    """默认的状态回调：什么都不做。"""


def _ignore_activity(activity: StatusActivity, detail: str) -> None:
    """默认的活动回调：什么都不做。"""


def _ignore_step_start(tokens_up: int, estimated: bool) -> None:
    """默认的本步开始回调：什么都不做。"""


def _ignore_step_update(tokens_down: int, estimated: bool) -> None:
    """默认的本步流式更新回调：什么都不做。"""


def _ignore_step_usage(usage: TokenUsage, elapsed: float) -> None:
    """默认的本步用量回调：什么都不做。"""


def _bind_activity(renderer: Any) -> OnActivity | None:
    """取渲染器的 activity(activity, detail)；没有则返回 None。"""
    method = getattr(renderer, "activity", None)
    if not callable(method):
        return None

    def call(activity: StatusActivity, detail: str) -> None:
        method(activity, detail)

    return call


def _bind_step_start(renderer: Any) -> OnStepStart | None:
    """把渲染器的 step_start(tokens_up, *, estimated=...) 适配成位置参数回调。"""
    method = getattr(renderer, "step_start", None)
    if not callable(method):
        return None

    def call(tokens_up: int, estimated: bool) -> None:
        method(tokens_up, estimated=estimated)

    return call


def _bind_step_update(renderer: Any) -> OnStepUpdate | None:
    """把渲染器的 step_update(tokens_down, *, estimated=...) 适配成位置参数回调。"""
    method = getattr(renderer, "step_update", None)
    if not callable(method):
        return None

    def call(tokens_down: int, estimated: bool) -> None:
        method(tokens_down, estimated=estimated)

    return call


def _bind_step_usage(renderer: Any) -> OnStepUsage | None:
    """取渲染器的 step_usage(usage, elapsed)；签名与 StepUsageRenderer 一致。"""
    method = getattr(renderer, "step_usage", None)
    if not callable(method):
        return None

    def call(usage: TokenUsage, elapsed: float) -> None:
        method(usage, elapsed)

    return call


# 子代理完成事件里保存的最终回答摘要最多多少字符（只用于审计，不进入父上下文）
MAX_SUBAGENT_SUMMARY_CHARS = 200



# 公开别名（满足 R4 跨模块公开导入规则）
ignore_text = _ignore_text
ignore_reasoning = _ignore_reasoning
ignore_tool_call = _ignore_tool_call
ignore_tool_result = _ignore_tool_result
ignore_usage = _ignore_usage
ignore_notice = _ignore_notice
ignore_status = _ignore_status
ignore_activity = _ignore_activity
ignore_step_start = _ignore_step_start
ignore_step_update = _ignore_step_update
ignore_step_usage = _ignore_step_usage
bind_activity = _bind_activity
bind_step_start = _bind_step_start
bind_step_update = _bind_step_update
bind_step_usage = _bind_step_usage
