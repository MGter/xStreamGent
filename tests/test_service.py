"""L0/L1 HTTP 服务：FastAPI + SSE、并发工具、错误分类、幂等、结构化和台账。"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from xsgent.config import Settings, load_settings
from xsgent.errors import NeedsHumanError
from xsgent.llm import (
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    TurnComplete,
)
from xsgent.service.api import ServiceTool, create_app
from xsgent.service.stores import (
    MemoryIdempotencyStore,
    MemoryUsageLedger,
    MySQLUsageLedger,
    RedisIdempotencyStore,
    UsageRecord,
)

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


async def asgi_call(
    app: Any, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, str], bytes]:
    """不依赖 httpx 的最小 ASGI 调用器（支持 StreamingResponse）。"""
    raw = json.dumps(body).encode() if body is not None else b""
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    status = 500
    headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status, headers
        if message["type"] == "http.response.start":
            status = int(message["status"])
            headers = {k.decode(): v.decode() for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"host", b"testserver"),
        ],
        "client": ("test", 123),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)
    return status, headers, b"".join(chunks)


def parse_sse(raw: bytes) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw.decode().strip().split("\n\n"):
        if not block.strip():
            continue
        name = "message"
        data = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[len("event: ") :]
            elif line.startswith("data: "):
                data += line[len("data: ") :]
        events.append((name, json.loads(data)))
    return events


def make_settings(tmp_path: Path, extra: str = "") -> Settings:
    path = tmp_path / "config.toml"
    path.write_text(
        'api_key = "k"\nmodel = "test-model"\n' + extra +
        "[pricing.test-model]\n"
        "input_per_million = 2.0\n"
        "output_per_million = 4.0\n"
        "cached_input_per_million = 0.5\n",
        encoding="utf8",
    )
    return load_settings(env={}, path=path)


class FakeServiceLLM:
    """按剧本产出流式事件；每次调用记录参数。"""

    def __init__(self, turns: list[list[StreamEvent] | Exception]) -> None:
        self.turns = list(turns)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.calls.append(
            {"messages": messages, "tools": tools, "response_format": response_format}
        )
        item = self.turns.pop(0)
        if isinstance(item, Exception):
            raise item
        for event in item:
            yield event

    async def aclose(self) -> None:
        self.closed = True


def _reply(text: str, usage: TokenUsage | None = None) -> list[StreamEvent]:
    return [
        TextDelta(text),
        TurnComplete(AssistantTurn(content=text), usage=usage),
    ]


async def test_health_and_tools_batch_twenty_concurrent_and_failure_isolation() -> None:
    active = 0
    peak = 0

    async def slow(args: dict[str, Any]) -> str:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio_sleep(0.05)
            return "ok"
        finally:
            active -= 1

    async def fail(_args: dict[str, Any]) -> str:
        raise RuntimeError("单个工具失败")

    async def human(_args: dict[str, Any]) -> str:
        raise NeedsHumanError("需要人工审批")

    tools = {
        "slow": ServiceTool("slow", "慢工具", slow),
        "fail": ServiceTool("fail", "失败工具", fail),
        "human": ServiceTool("human", "需人工工具", human),
    }
    app = create_app(tools=tools)

    status, _, raw = await asgi_call(app, "GET", "/healthz")
    assert status == 200 and json.loads(raw)["status"] == "ok"

    calls = [{"name": "slow"} for _ in range(18)]
    calls.extend([{"name": "fail"}, {"name": "human"}])
    started = time.monotonic()
    status, _, raw = await asgi_call(app, "POST", "/v1/tools/batch", {"calls": calls})
    elapsed = time.monotonic() - started
    payload = json.loads(raw)
    assert status == 200
    assert len(payload["results"]) == 20
    assert all(item["ok"] and item["result"] == "ok" for item in payload["results"][:18])
    assert payload["results"][18]["ok"] is False
    assert payload["results"][18]["kind"] == "non_retryable"
    assert "单个工具失败" in payload["results"][18]["error"]
    assert payload["results"][19]["kind"] == "needs_human"
    assert peak == 18  # 18 个慢工具同时在跑
    assert elapsed < 0.8  # 串行至少要 18 * 0.05 = 0.9s（留出 xdist 并行调度余量）

    # 并发上限：9 个慢调用、max_concurrency=3 时峰值不超过 3
    active = peak = 0
    status, _, raw = await asgi_call(
        app,
        "POST",
        "/v1/tools/batch",
        {"calls": [{"name": "slow"} for _ in range(9)], "max_concurrency": 3},
    )
    assert status == 200 and peak <= 3

    # 未知工具与超时
    status, _, raw = await asgi_call(
        app,
        "POST",
        "/v1/tools/batch",
        {"calls": [{"name": "missing"}], "timeout_seconds": 0.01},
    )
    result = json.loads(raw)["results"][0]
    assert result["ok"] is False and result["kind"] == "non_retryable"

    async def very_slow(_args: dict[str, Any]) -> str:
        await asyncio_sleep(1.0)
        return "late"

    app2 = create_app(tools={"very_slow": ServiceTool("very_slow", "很慢", very_slow)})
    status, _, raw = await asgi_call(
        app2,
        "POST",
        "/v1/tools/batch",
        {"calls": [{"name": "very_slow"}], "timeout_seconds": 0.05},
    )
    result = json.loads(raw)["results"][0]
    assert result["ok"] is False and result["kind"] == "retryable"


async def asyncio_sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


async def test_chat_stream_sse_cost_and_idempotency(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    fake = FakeServiceLLM(
        [_reply("你好", TokenUsage(1000, 500, 1500, cached_tokens=200))]
    )
    store = MemoryIdempotencyStore()
    ledger = MemoryUsageLedger()
    app = create_app(
        settings=settings,
        llm_factory=lambda _settings: cast(Any, fake),
        idempotency=store,
        ledger=ledger,
    )
    body = {
        "messages": [{"role": "user", "content": "打个招呼"}],
        "session_id": "s-1",
        "idempotency_key": "req-1",
    }
    status, headers, raw = await asgi_call(app, "POST", "/v1/chat/stream", body)
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    events = parse_sse(raw)
    assert [name for name, _ in events] == ["delta", "usage", "cost", "done"]
    assert events[0][1]["text"] == "你好"
    assert events[1][1]["total_tokens"] == 1500
    assert events[2][1]["total_cost"] == pytest.approx(0.0037)
    assert events[3][1]["cached"] is False
    assert fake.closed is True
    assert len(ledger.entries) == 1
    entry = ledger.entries[0]
    assert entry.session_id == "s-1" and entry.total_tokens == 1500
    assert entry.cost == pytest.approx(0.0037) and entry.currency == "USD"

    # 同一幂等键重放：不调用模型、不再记一笔账，事件带 cached=True
    status, _, raw = await asgi_call(app, "POST", "/v1/chat/stream", body)
    replay_events = parse_sse(raw)
    assert len(fake.calls) == 1
    assert len(ledger.entries) == 1
    assert replay_events[0][1] == {"text": "你好", "cached": True}
    assert replay_events[-1][0] == "done" and replay_events[-1][1]["cached"] is True

    status, _, raw = await asgi_call(app, "GET", "/v1/usage")
    usage_payload = json.loads(raw)
    assert status == 200 and len(usage_payload["usage"]) == 1
    assert usage_payload["usage"][0]["request_id"] == entry.request_id


async def test_chat_stream_classifies_error(tmp_path: Path) -> None:
    fake = FakeServiceLLM([ConnectionError("上游断开")])
    app = create_app(
        settings=make_settings(tmp_path),
        llm_factory=lambda _settings: cast(Any, fake),
        idempotency=MemoryIdempotencyStore(),
        ledger=MemoryUsageLedger(),
    )
    status, _, raw = await asgi_call(
        app,
        "POST",
        "/v1/chat/stream",
        {"messages": [{"role": "user", "content": "hi"}]},
    )
    assert status == 200
    events = parse_sse(raw)
    assert events[-1][0] == "error"
    assert events[-1][1]["kind"] == "retryable"
    assert "上游断开" in events[-1][1]["message"]


async def test_chat_structured_retry_and_limit(tmp_path: Path) -> None:
    usage = TokenUsage(10, 5, 15)
    fake = FakeServiceLLM([_reply("不是 JSON", usage), _reply('{"answer": "ok"}', usage)])
    ledger = MemoryUsageLedger()
    app = create_app(
        settings=make_settings(tmp_path),
        llm_factory=lambda _settings: cast(Any, fake),
        idempotency=MemoryIdempotencyStore(),
        ledger=ledger,
    )
    body = {
        "messages": [{"role": "user", "content": "返回 JSON"}],
        "response_schema": SCHEMA,
        "session_id": "s-2",
    }
    status, _, raw = await asgi_call(app, "POST", "/v1/chat/structured", body)
    payload = json.loads(raw)
    assert status == 200
    assert payload["data"] == {"answer": "ok"}
    assert payload["attempts"] == 2
    assert payload["usage"]["total_tokens"] == 30
    assert fake.calls[0]["response_format"]["type"] == "json_schema"
    assert len(ledger.entries) == 1

    # 超过重试上限：返回 422，带尝试次数和错误列表
    fake2 = FakeServiceLLM([_reply("bad", usage), _reply("bad again", usage)])
    ledger2 = MemoryUsageLedger()
    app2 = create_app(
        settings=make_settings(tmp_path, extra="structured_max_attempts = 2\n"),
        llm_factory=lambda _settings: cast(Any, fake2),
        idempotency=MemoryIdempotencyStore(),
        ledger=ledger2,
    )
    status, _, raw = await asgi_call(app2, "POST", "/v1/chat/structured", body)
    payload = json.loads(raw)
    assert status == 422
    assert payload["attempts"] == 2
    assert payload["errors"]
    assert payload["kind"] == "non_retryable"
    assert len(fake2.calls) == 2
    assert len(ledger2.entries) == 1


async def test_redis_and_mysql_adapters_with_fakes() -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}
            self.closed = False

        async def get(self, key: str) -> str | None:
            return self.data.get(key)

        async def set(self, key: str, value: str, ex: int) -> None:
            self.data[key] = value

        async def aclose(self) -> None:
            self.closed = True

    redis_client = FakeRedis()
    redis_store = RedisIdempotencyStore(redis_client)
    await redis_store.set("k", "v", ttl_seconds=10)
    assert await redis_store.get("k") == "v"
    await redis_store.aclose()
    assert redis_client.closed is True

    class FakeCursor:
        def __init__(self, pool: FakePool) -> None:
            self.pool = pool
            self.rows: list[tuple[Any, ...]] = []

        async def __aenter__(self) -> FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            self.pool.statements.append((sql, params))
            if sql.startswith("SELECT"):
                self.rows = self.pool.select_rows

        async def fetchall(self) -> list[tuple[Any, ...]]:
            return self.rows

    class FakeConn:
        def __init__(self, pool: FakePool) -> None:
            self.pool = pool

        async def __aenter__(self) -> FakeConn:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def cursor(self) -> FakeCursor:
            return FakeCursor(self.pool)

    class FakePool:
        def __init__(self) -> None:
            self.statements: list[tuple[str, Any]] = []
            self.select_rows: list[tuple[Any, ...]] = []
            self.closed = False

        def acquire(self) -> FakeConn:
            return FakeConn(self)

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            pass

    pool = FakePool()
    ledger = MySQLUsageLedger(pool)
    await ledger.ensure_schema()
    assert "CREATE TABLE" in pool.statements[0][0]
    await ledger.record(
        UsageRecord(
            request_id="r1",
            session_id=None,
            endpoint="/v1/chat/stream",
            model="m",
            prompt_tokens=1,
            completion_tokens=2,
            total_tokens=3,
            cached_tokens=0,
            cost=0.01,
            currency="USD",
        )
    )
    insert_sql, insert_params = pool.statements[-1]
    assert "INSERT INTO usage_ledger" in insert_sql
    assert insert_params[0] == "r1" and insert_params[8] == 0.01
    pool.select_rows = [
        ("r1", None, "/v1/chat/stream", "m", 1, 2, 3, 0, 0.01, "USD", "2026-12-22")
    ]
    rows = await ledger.recent(5)
    assert len(rows) == 1 and rows[0].request_id == "r1" and rows[0].cost == 0.01
    await ledger.aclose()
    assert pool.closed is True
