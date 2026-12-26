"""独立判断遥测。记录失败不影响调用方的审计、异常或取消语义。"""

import asyncio
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

DecisionEmitter = Callable[[str, dict[str, Any]], None]


@dataclass
class DecisionResult:
    summary: str = ""
    failed: bool = False
    response_model: str = ""
    attempts: int = 1


@contextmanager
def trace_decision(
    emit: DecisionEmitter | None,
    kind: str,
    model: str | None,
    *,
    parent: str = "trunk",
    **links: str | int | list[str] | None,
) -> Iterator[DecisionResult]:
    fields = dict(decision_id=uuid4().hex, kind=kind, parent=parent, model=model, **links)
    result = DecisionResult()
    if emit is not None:
        with suppress(Exception):
            emit("decision/started", fields.copy())
    started = time.monotonic()
    status = "cancelled"
    try:
        yield result
        status = "failed" if result.failed else "completed"
    except asyncio.CancelledError:
        result.summary = "已取消"
        raise
    except Exception as exc:
        # 异常消息可能含请求正文，只保留错误类型。
        result.summary = type(exc.__cause__ or exc).__name__
        status = "failed"
        raise
    finally:
        if emit is not None:
            with suppress(Exception):
                emit(
                    "decision/completed",
                    {
                        **fields,
                        "status": status,
                        "response_model": result.response_model,
                        "attempts": result.attempts,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                        "summary": result.summary[:240],
                        "returned": status != "cancelled",
                    },
                )
