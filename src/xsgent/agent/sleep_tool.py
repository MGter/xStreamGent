"""回合内短等待内置工具（`sleep`）：用于 ≤ 120 秒的短暂等待，与 `schedule` 划清边界。

位于 L1 ``xsgent.agent`` 层，仅依赖标准库与 pydantic：
- 支持整数或小数秒数（大于 0，最长 120 秒）；
- 只读、无副作用、免审批，主会话与子代理均可直接调用；
- 等待期间按固定步长检查用户插话回调，收到新消息立即提前唤醒；
- `asyncio.CancelledError` 直接向上传播，保证取消即时生效。
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionToolParam

SLEEP_TOOL_NAME = "sleep"
MAX_SLEEP_SECONDS = 120
MAX_SLEEP_REASON_CHARS = 120
SLEEP_POLL_INTERVAL = 0.2

SLEEP_TOOL_DESCRIPTION = (
    "在当前回合内进行短暂等待（最长 120 秒，只读、无副作用、免审批）。"
    "适合等待远端服务启动、编码器预热或指标稳定；等待期间若收到用户新消息会立即提前唤醒。"
    "不要用 `run_command(\"sleep ...\")` 替代本工具。"
    "等待本机后台命令请优先用 `command_output(job_id=..., wait_seconds=...)`；"
    "超过 2 分钟的延后或定期任务请改用 `schedule` 工具。"
)


class SleepToolArgs(BaseModel):
    """内置 ``sleep`` 工具的参数。"""

    seconds: float = Field(description="等待秒数（大于 0，最长 120 秒；支持整数或小数）")
    reason: str | None = Field(
        default=None,
        description="简短说明等待原因（如“等待编码器预热”），会显示在状态行",
    )


def sleep_tool_schema() -> ChatCompletionToolParam:
    """发给模型的 ``sleep`` 工具定义。"""
    return {
        "type": "function",
        "function": {
            "name": SLEEP_TOOL_NAME,
            "description": SLEEP_TOOL_DESCRIPTION,
            "parameters": SleepToolArgs.model_json_schema(),
        },
    }


def _normalize_reason(raw: str | None) -> str:
    if not raw:
        return ""
    collapsed = " ".join(raw.split())
    if len(collapsed) > MAX_SLEEP_REASON_CHARS:
        return collapsed[:MAX_SLEEP_REASON_CHARS]
    return collapsed


def _format_sleep_seconds(seconds: float) -> str:
    if seconds >= 1 and float(seconds).is_integer():
        return f"{int(seconds)}s"
    return f"{seconds:g}s"


async def execute_sleep(
    args: SleepToolArgs,
    *,
    allow_schedule_hint: bool = True,
    should_wake: Callable[[], bool] | None = None,
    poll_interval: float = SLEEP_POLL_INTERVAL,
) -> str:
    """执行一次短等待；超限返回清晰引导文案，收到插话时提前唤醒。"""
    seconds = args.seconds
    if not math.isfinite(seconds) or seconds <= 0:
        return "错误：seconds 必须是大于 0 的有限数值。"
    if seconds > MAX_SLEEP_SECONDS:
        if allow_schedule_hint:
            return (
                f"错误：sleep 最长允许 {MAX_SLEEP_SECONDS} 秒（收到 {seconds:g} 秒）。"
                "超过 2 分钟的延后或定期任务，请改用内置 schedule 工具"
                f'（如 kind="once", delay_seconds={round(seconds)}, session_id="current"），'
                "避免长时间等待阻塞当前回合或导致上下文缓存失效。"
            )
        return (
            f"错误：sleep 最长允许 {MAX_SLEEP_SECONDS} 秒（收到 {seconds:g} 秒）。"
            "如需更长等待，请拆分检查间隔或向主会话回报由主会话安排定时任务。"
        )

    reason = _normalize_reason(args.reason)
    reason_suffix = f"（原因：{reason}）" if reason else ""
    started = time.monotonic()
    deadline = started + seconds
    step = max(0.01, poll_interval)
    woken = False

    while True:
        if should_wake is not None and should_wake():
            woken = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(remaining, step))

    elapsed = max(0.0, time.monotonic() - started)
    if woken:
        planned = _format_sleep_seconds(seconds)
        return (
            f"已等待 {elapsed:.1f}s（原计划 {planned}）{reason_suffix}，"
            "因收到用户新消息提前唤醒，请先处理用户补充内容。"
        )
    return f"已等待 {elapsed:.1f}s{reason_suffix}。"
