"""可选 HTTP 服务（L0 练习）：FastAPI + SSE + 受限并发工具 + 幂等 + 用量台账。

启动：``xsgent-service``（或 ``uvicorn xsgent.service.api:app``），需要安装 ``service`` 扩展：

```bash
uv pip install -e ".[service]"
```

接口：
- ``GET /healthz`` / ``GET /readyz``：存活与就绪信息；
- ``POST /v1/tools/batch``：并发执行一批异步工具（默认最多 20 并发），单点失败不影响其他调用，
  失败结果带 ``retryable / non_retryable / needs_human`` 三分类；
- ``POST /v1/chat/stream``：SSE 流式对话（``delta / reasoning / usage / cost / done / error``），
  支持 ``idempotency_key``，重放同一请求直接返回缓存、不重复调用模型；
- ``POST /v1/chat/structured``：按 JSON Schema 输出结构化结果，校验失败把错误反馈给模型重试，
  次数上限来自配置 ``structured_max_attempts``；
- ``GET /v1/usage``：查看最近的用量台账。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from xsgent import __version__
from xsgent.agent.cost import calculate_cost, cost_to_dict
from xsgent.agent.structured import StructuredOutputError, generate_structured
from xsgent.config import (
    DEFAULT_MAX_PARALLEL_TOOLS,
    ConfigError,
    ModelPrice,
    Settings,
    find_model_price,
    load_settings,
    normalize_model_name,
)
from xsgent.errors import ErrorKind, classify_error
from xsgent.llm import (
    LLM,
    ReasoningDelta,
    TextDelta,
    TokenUsage,
    TurnComplete,
)
from xsgent.service.stores import (
    IdempotencyStore,
    MemoryIdempotencyStore,
    MemoryUsageLedger,
    MySQLUsageLedger,
    RedisIdempotencyStore,
    UsageLedger,
    UsageRecord,
    dumps_result,
)

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

_log = logging.getLogger("xsgent.service")

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}

ToolHandler = Callable[[dict[str, Any]], Awaitable[Any] | Any]


def sse_event(event: str, data: Any) -> str:
    """按 SSE 格式编码一个事件。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


@dataclass(frozen=True)
class ServiceTool:
    """服务端可调用的一个工具。"""

    name: str
    description: str
    handler: ToolHandler


async def _echo_handler(args: dict[str, Any]) -> str:
    return json.dumps(args, ensure_ascii=False)


async def _sleep_handler(args: dict[str, Any]) -> str:
    seconds = args.get("seconds", 0)
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or seconds < 0:
        raise ValueError("seconds 必须是非负数字")
    if seconds > 30:
        raise ValueError("seconds 不能超过 30")
    await asyncio.sleep(float(seconds))
    return f"slept {seconds}s"


async def _fail_handler(args: dict[str, Any]) -> str:
    raise RuntimeError(str(args.get("message", "故意失败")))


async def _add_handler(args: dict[str, Any]) -> str:
    a = args.get("a")
    b = args.get("b")
    if (
        isinstance(a, bool)
        or isinstance(b, bool)
        or not isinstance(a, int | float)
        or not isinstance(b, int | float)
    ):
        raise ValueError("a 和 b 必须是数字")
    return json.dumps({"sum": a + b})


def default_tools() -> dict[str, ServiceTool]:
    """最小示例工具集：便于本地验证并发、失败隔离与参数校验。"""
    return {
        "echo": ServiceTool("echo", "原样返回参数", _echo_handler),
        "sleep": ServiceTool("sleep", "异步等待指定秒数", _sleep_handler),
        "fail": ServiceTool("fail", "总是抛异常，用于测试单点失败隔离", _fail_handler),
        "add": ServiceTool("add", "两个数字相加，校验参数类型", _add_handler),
    }


class ServiceDeps:
    """服务依赖：测试可注入假 LLM、内存存储与自定义工具。"""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        llm_factory: Callable[[Settings], LLM] | None = None,
        idempotency: IdempotencyStore | None = None,
        ledger: UsageLedger | None = None,
        tools: dict[str, ServiceTool] | None = None,
        max_concurrent_tools: int = DEFAULT_MAX_PARALLEL_TOOLS,
        tool_timeout_seconds: float = 30.0,
    ) -> None:
        self.settings = settings
        self.llm_factory = llm_factory
        self.idempotency = idempotency
        self.ledger = ledger
        self.tools = tools if tools is not None else default_tools()
        self.max_concurrent_tools = max_concurrent_tools
        self.tool_timeout_seconds = tool_timeout_seconds
        self._ready = False
        self._owns_idempotency = False
        self._owns_ledger = False

    def get_settings(self) -> Settings:
        if self.settings is None:
            self.settings = load_settings()
        return self.settings

    def make_llm(self, settings: Settings) -> LLM:
        if self.llm_factory is not None:
            return self.llm_factory(settings)
        return LLM(settings)

    async def ensure_backends(self) -> None:
        """首次使用时连接 Redis / MySQL；未配置则退回进程内实现。"""
        if self._ready:
            return
        if self.idempotency is None:
            url = os.environ.get("XSGENT_REDIS_URL", "").strip()
            if url:
                self.idempotency = await RedisIdempotencyStore.from_url(url)
            else:
                self.idempotency = MemoryIdempotencyStore()
            self._owns_idempotency = True
        if self.ledger is None:
            host = os.environ.get("XSGENT_MYSQL_HOST", "").strip()
            if host:
                self.ledger = await MySQLUsageLedger.connect(
                    host=host,
                    port=int(os.environ.get("XSGENT_MYSQL_PORT", "3306")),
                    user=os.environ.get("XSGENT_MYSQL_USER", "xsgent"),
                    password=os.environ.get("XSGENT_MYSQL_PASSWORD", ""),
                    database=os.environ.get("XSGENT_MYSQL_DATABASE", "xsgent"),
                )
            else:
                self.ledger = MemoryUsageLedger()
            self._owns_ledger = True
        self._ready = True

    async def aclose(self) -> None:
        if self._owns_idempotency and isinstance(self.idempotency, RedisIdempotencyStore):
            await self.idempotency.aclose()
        if self._owns_ledger and isinstance(self.ledger, MySQLUsageLedger):
            await self.ledger.aclose()
        self._ready = False


class ToolCallItem(BaseModel):
    id: str | None = None
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolBatchRequest(BaseModel):
    calls: list[ToolCallItem] = Field(min_length=1, max_length=200)
    max_concurrency: int | None = Field(default=None, ge=1, le=200)
    timeout_seconds: float | None = Field(default=None, gt=0, le=300)


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ChatStreamRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1)
    session_id: str | None = None
    model: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class StructuredRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1)
    response_schema: dict[str, Any]
    session_id: str | None = None
    model: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


def _to_messages(items: list[ChatMessage]) -> list[ChatCompletionMessageParam]:
    return [
        cast("ChatCompletionMessageParam", {"role": item.role, "content": item.content})
        for item in items
    ]


def _usage_dict(usage: TokenUsage) -> dict[str, int]:
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
        "cached_tokens": usage.cached_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
    }


def _cost_dict(usage: TokenUsage, settings: Settings, model: str) -> dict[str, float | str] | None:
    price: ModelPrice | None = find_model_price(settings, model)
    if price is None:
        return None
    return cost_to_dict(calculate_cost(usage, price))


def _status_for_kind(kind: ErrorKind) -> int:
    if kind is ErrorKind.RETRYABLE:
        return 503
    if kind is ErrorKind.NEEDS_HUMAN:
        return 403
    return 400


async def _record_usage(
    ledger: UsageLedger,
    *,
    request_id: str,
    session_id: str | None,
    endpoint: str,
    model: str,
    usage: TokenUsage,
    cost: dict[str, float | str] | None,
) -> None:
    try:
        await ledger.record(
            UsageRecord(
                request_id=request_id,
                session_id=session_id,
                endpoint=endpoint,
                model=model,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens,
                cached_tokens=usage.cached_tokens,
                cost=float(cost["total_cost"]) if cost is not None else None,
                currency=str(cost["currency"]) if cost is not None else None,
            )
        )
    except Exception as exc:  # 台账写失败不拖垮主流程，但要留日志
        _log.warning("用量台账写入失败：%s", exc)


def create_app(
    *,
    settings: Settings | None = None,
    llm_factory: Callable[[Settings], LLM] | None = None,
    idempotency: IdempotencyStore | None = None,
    ledger: UsageLedger | None = None,
    tools: dict[str, ServiceTool] | None = None,
    max_concurrent_tools: int = DEFAULT_MAX_PARALLEL_TOOLS,
    tool_timeout_seconds: float = 30.0,
) -> FastAPI:
    """创建 FastAPI 应用；默认参数从配置与环境读取。"""
    deps = ServiceDeps(
        settings=settings,
        llm_factory=llm_factory,
        idempotency=idempotency,
        ledger=ledger,
        tools=tools,
        max_concurrent_tools=max_concurrent_tools,
        tool_timeout_seconds=tool_timeout_seconds,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        active = cast(ServiceDeps, application.state.deps)
        await active.ensure_backends()
        try:
            yield
        finally:
            await active.aclose()

    app = FastAPI(title="xsgent service", version=__version__, lifespan=lifespan)
    app.state.deps = deps

    def _deps(request: Request) -> ServiceDeps:
        return cast(ServiceDeps, request.app.state.deps)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "xsgent-service", "version": __version__}

    @app.get("/readyz")
    async def readyz(request: Request) -> dict[str, Any]:
        d = _deps(request)
        await d.ensure_backends()
        return {
            "status": "ok",
            "idempotency": type(d.idempotency).__name__,
            "ledger": type(d.ledger).__name__,
            "tools": sorted(d.tools),
            "max_concurrent_tools": d.max_concurrent_tools,
        }

    @app.post("/v1/tools/batch")
    async def tools_batch(payload: ToolBatchRequest, request: Request) -> dict[str, Any]:
        d = _deps(request)
        concurrency = payload.max_concurrency or d.max_concurrent_tools
        timeout = (
            payload.timeout_seconds
            if payload.timeout_seconds is not None
            else d.tool_timeout_seconds
        )
        callables: list[Callable[[], Awaitable[str]]] = []
        for item in payload.calls:
            tool = d.tools.get(item.name)
            if tool is None:
                name = item.name

                async def missing(name: str = name) -> str:
                    raise ValueError(f"未知工具：{name}")

                callables.append(missing)
                continue

            async def invoke(
                handler: ToolHandler = tool.handler,
                arguments: dict[str, Any] = item.arguments,
            ) -> str:
                result = handler(arguments)
                if inspect.isawaitable(result):
                    result = await result
                if isinstance(result, str):
                    return result
                return json.dumps(result, ensure_ascii=False, default=str)

            callables.append(invoke)

        from xsgent.agent.parallel import run_bounded

        outcomes = await run_bounded(
            callables, max_concurrency=concurrency, timeout=timeout
        )
        results = []
        for item, outcome in zip(payload.calls, outcomes, strict=True):
            results.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "ok": outcome.ok,
                    "result": outcome.value if outcome.ok else None,
                    "error": outcome.error,
                    "kind": outcome.kind.value if outcome.kind is not None else None,
                    "seconds": round(outcome.seconds, 4),
                }
            )
        return {"ok": all(outcome.ok for outcome in outcomes), "results": results}

    @app.post("/v1/chat/stream")
    async def chat_stream(payload: ChatStreamRequest, request: Request) -> Response:
        d = _deps(request)
        await d.ensure_backends()
        try:
            base_settings = d.get_settings()
        except ConfigError as exc:
            return JSONResponse(
                {"error": str(exc), "kind": ErrorKind.NON_RETRYABLE.value}, status_code=500
            )
        model = base_settings.model
        if payload.model:
            try:
                model = normalize_model_name(payload.model)
            except ValueError as exc:
                return JSONResponse(
                    {"error": str(exc), "kind": ErrorKind.NON_RETRYABLE.value}, status_code=400
                )
        turn_settings = (
            base_settings.model_copy(update={"model": model})
            if model != base_settings.model
            else base_settings
        )
        messages = _to_messages(payload.messages)
        store = d.idempotency
        ledger = d.ledger
        assert store is not None and ledger is not None
        cache_key = f"xsgent:chat:{payload.idempotency_key}" if payload.idempotency_key else None
        if cache_key is not None:
            cached_raw = await store.get(cache_key)
            if cached_raw is not None:
                cached_payload = json.loads(cached_raw)

                async def replay():
                    text = str(cached_payload.get("text", ""))
                    if text:
                        yield sse_event("delta", {"text": text, "cached": True})
                    if cached_payload.get("usage") is not None:
                        yield sse_event("usage", cached_payload["usage"])
                    if cached_payload.get("cost") is not None:
                        yield sse_event("cost", cached_payload["cost"])
                    yield sse_event(
                        "done",
                        {
                            "session_id": payload.session_id,
                            "model": cached_payload.get("model", model),
                            "cached": True,
                        },
                    )

                return StreamingResponse(
                    replay(), media_type="text/event-stream", headers=SSE_HEADERS
                )

        request_id = uuid.uuid4().hex

        async def event_stream():
            llm = d.make_llm(turn_settings)
            parts: list[str] = []
            final_text = ""
            usage: TokenUsage | None = None
            try:
                async for event in llm.stream_turn(messages):
                    if isinstance(event, TextDelta):
                        parts.append(event.text)
                        yield sse_event("delta", {"text": event.text})
                    elif isinstance(event, ReasoningDelta):
                        yield sse_event("reasoning", {"text": event.text})
                    elif isinstance(event, TurnComplete):
                        usage = event.usage
                        final_text = event.turn.content or "".join(parts)
                text = final_text or "".join(parts)
                usage_payload = _usage_dict(usage) if usage is not None else None
                cost_payload = (
                    _cost_dict(usage, turn_settings, model) if usage is not None else None
                )
                if usage is not None:
                    await _record_usage(
                        ledger,
                        request_id=request_id,
                        session_id=payload.session_id,
                        endpoint="/v1/chat/stream",
                        model=model,
                        usage=usage,
                        cost=cost_payload,
                    )
                if cache_key is not None:
                    await store.set(
                        cache_key,
                        dumps_result(
                            {
                                "text": text,
                                "usage": usage_payload,
                                "cost": cost_payload,
                                "model": model,
                            }
                        ),
                        3600,
                    )
                if usage_payload is not None:
                    yield sse_event("usage", usage_payload)
                if cost_payload is not None:
                    yield sse_event("cost", cost_payload)
                yield sse_event(
                    "done",
                    {
                        "session_id": payload.session_id,
                        "model": model,
                        "chars": len(text),
                        "cached": False,
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                kind = classify_error(exc)
                yield sse_event("error", {"message": str(exc), "kind": kind.value})
            finally:
                aclose = getattr(llm, "aclose", None)
                if aclose is not None:
                    with contextlib.suppress(Exception):
                        await aclose()

        return StreamingResponse(
            event_stream(), media_type="text/event-stream", headers=SSE_HEADERS
        )

    @app.post("/v1/chat/structured")
    async def chat_structured(payload: StructuredRequest, request: Request) -> Response:
        d = _deps(request)
        await d.ensure_backends()
        try:
            base_settings = d.get_settings()
        except ConfigError as exc:
            return JSONResponse(
                {"error": str(exc), "kind": ErrorKind.NON_RETRYABLE.value}, status_code=500
            )
        model = base_settings.model
        if payload.model:
            try:
                model = normalize_model_name(payload.model)
            except ValueError as exc:
                return JSONResponse(
                    {"error": str(exc), "kind": ErrorKind.NON_RETRYABLE.value}, status_code=400
                )
        turn_settings = (
            base_settings.model_copy(update={"model": model})
            if model != base_settings.model
            else base_settings
        )
        messages = _to_messages(payload.messages)
        store = d.idempotency
        ledger = d.ledger
        assert store is not None and ledger is not None
        cache_key = (
            f"xsgent:structured:{payload.idempotency_key}" if payload.idempotency_key else None
        )
        if cache_key is not None:
            cached_raw = await store.get(cache_key)
            if cached_raw is not None:
                return JSONResponse({**json.loads(cached_raw), "cached": True})

        request_id = uuid.uuid4().hex
        llm = d.make_llm(turn_settings)
        try:
            result = await generate_structured(
                llm,
                messages,
                payload.response_schema,
                max_attempts=turn_settings.structured_max_attempts,
            )
        except StructuredOutputError as exc:
            usage_payload = _usage_dict(exc.usage)
            cost_payload = _cost_dict(exc.usage, turn_settings, model)
            await _record_usage(
                ledger,
                request_id=request_id,
                session_id=payload.session_id,
                endpoint="/v1/chat/structured",
                model=model,
                usage=exc.usage,
                cost=cost_payload,
            )
            return JSONResponse(
                {
                    "error": str(exc),
                    "kind": ErrorKind.NON_RETRYABLE.value,
                    "attempts": exc.attempts,
                    "errors": list(exc.errors),
                    "usage": usage_payload,
                    "cost": cost_payload,
                },
                status_code=422,
            )
        except Exception as exc:
            kind = classify_error(exc)
            return JSONResponse(
                {"error": str(exc), "kind": kind.value},
                status_code=_status_for_kind(kind),
            )
        finally:
            aclose = getattr(llm, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()

        usage_payload = _usage_dict(result.usage)
        cost_payload = _cost_dict(result.usage, turn_settings, model)
        await _record_usage(
            ledger,
            request_id=request_id,
            session_id=payload.session_id,
            endpoint="/v1/chat/structured",
            model=model,
            usage=result.usage,
            cost=cost_payload,
        )
        body = {
            "data": result.value,
            "attempts": result.attempts,
            "usage": usage_payload,
            "cost": cost_payload,
            "model": model,
        }
        if cache_key is not None:
            await store.set(cache_key, dumps_result(body), 3600)
        return JSONResponse(body)

    @app.get("/v1/usage")
    async def usage(request: Request, limit: int = 20) -> dict[str, Any]:
        d = _deps(request)
        await d.ensure_backends()
        assert d.ledger is not None
        entries = await d.ledger.recent(max(1, min(limit, 200)))
        return {"usage": [entry.to_dict() for entry in entries]}

    return app


# 供 `uvicorn xsgent.service.api:app` 使用；不会在导入时读取配置或连接服务
app = create_app()


def main() -> None:
    """`xsgent-service` 入口：启动 HTTP 服务。"""
    import uvicorn

    host = os.environ.get("XSGENT_SERVICE_HOST", "127.0.0.1")
    port = int(os.environ.get("XSGENT_SERVICE_PORT", "8000"))
    uvicorn.run(create_app(), host=host, port=port)


__all__ = ["create_app", "main", "sse_event"]
