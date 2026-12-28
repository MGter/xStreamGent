"""统一异常分类：可重试 / 不可重试 / 需要人工介入。

L0 的判据之一是“异常要分成三类”。这里给出一个最小但可复用的分类器：

- ``RETRYABLE``：超时、连接中断、HTTP 429 / 5xx，等待后可再试；
- ``NON_RETRYABLE``：参数错误、鉴权失败、4xx 等，重试只会重复失败；
- ``NEEDS_HUMAN``：权限不足、需要审批、人工闸门，只能等人处理。

工具执行、HTTP 服务与 LLM 重试都走同一套分类，避免各模块各写一份规则。
"""

from __future__ import annotations

from enum import StrEnum


class ErrorKind(StrEnum):
    """异常的三分类。"""

    RETRYABLE = "retryable"
    NON_RETRYABLE = "non_retryable"
    NEEDS_HUMAN = "needs_human"


class ToolError(Exception):
    """工具执行失败，错误信息作为结果反馈给模型。"""


class NeedsHumanError(RuntimeError):
    """需要人工介入才能继续（审批、权限、沙箱策略等）。"""


def _classify_direct(exc: BaseException) -> ErrorKind | None:
    """只看异常自身；无法判断时返回 None。"""
    if isinstance(exc, (NeedsHumanError, PermissionError)):
        return ErrorKind.NEEDS_HUMAN
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        if status == 429 or status >= 500:
            return ErrorKind.RETRYABLE
        if 400 <= status < 500:
            return ErrorKind.NON_RETRYABLE
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return ErrorKind.RETRYABLE
    # 第三方 SDK 的连接/超时异常常以自定义类名表示（如 APIConnectionError / APITimeoutError）
    name = type(exc).__name__.lower()
    if "timeout" in name or "connection" in name:
        return ErrorKind.RETRYABLE
    return None


def classify_error(exc: BaseException) -> ErrorKind:
    """把异常归入三类之一；未知异常按不可重试处理（fail-closed）。

    包装异常（如 ``LLMError``）自身不带状态码时，继续看 ``__cause__``，
    这样业务层保留原始重试判断。
    """
    direct = _classify_direct(exc)
    if direct is not None:
        return direct
    cause = exc.__cause__
    if cause is not None and cause is not exc:
        from_cause = _classify_direct(cause)
        if from_cause is not None:
            return from_cause
    return ErrorKind.NON_RETRYABLE
