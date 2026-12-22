"""统一异常三分类：可重试 / 不可重试 / 需要人工介入。"""

from __future__ import annotations

from xsgent.errors import ErrorKind, NeedsHumanError, classify_error


class _StatusError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


def test_retryable_errors() -> None:
    assert classify_error(TimeoutError("slow")) is ErrorKind.RETRYABLE
    assert classify_error(ConnectionResetError("reset")) is ErrorKind.RETRYABLE
    assert classify_error(_StatusError(429)) is ErrorKind.RETRYABLE
    assert classify_error(_StatusError(500)) is ErrorKind.RETRYABLE
    assert classify_error(_StatusError(503)) is ErrorKind.RETRYABLE


def test_non_retryable_errors() -> None:
    assert classify_error(ValueError("bad args")) is ErrorKind.NON_RETRYABLE
    assert classify_error(_StatusError(400)) is ErrorKind.NON_RETRYABLE
    assert classify_error(_StatusError(401)) is ErrorKind.NON_RETRYABLE
    assert classify_error(RuntimeError("unknown")) is ErrorKind.NON_RETRYABLE


def test_human_errors() -> None:
    assert classify_error(PermissionError("denied")) is ErrorKind.NEEDS_HUMAN
    assert classify_error(NeedsHumanError("需要审批")) is ErrorKind.NEEDS_HUMAN


def test_wrapper_uses_cause_for_classification() -> None:
    try:
        try:
            raise _StatusError(503)
        except Exception as inner:
            raise RuntimeError("包装后的错误") from inner
    except RuntimeError as outer:
        assert classify_error(outer) is ErrorKind.RETRYABLE
