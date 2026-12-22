"""服务端持久化接口：Redis 幂等缓存与 MySQL 用量台账（带内存实现便于测试）。

- ``IdempotencyStore``：按幂等键保存一次请求的结果，重放同一请求直接返回缓存，
  不会重复调用模型 / 重复计费；
- ``UsageLedger``：记录每次模型调用的 Token 与折算费用，供审计与对账。

真实实现只在环境变量配置后启用：``XSGENT_REDIS_URL``、``XSGENT_MYSQL_*``。
"""

from __future__ import annotations

import importlib
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Protocol


class IdempotencyStore(Protocol):
    """幂等键 → 序列化结果。"""

    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, ttl_seconds: int = 3600) -> None: ...


class MemoryIdempotencyStore:
    """进程内幂等缓存（测试与单进程演示用）。"""

    def __init__(self) -> None:
        self._items: dict[str, tuple[str, float]] = {}

    async def get(self, key: str) -> str | None:
        item = self._items.get(key)
        if item is None:
            return None
        value, expires_at = item
        if expires_at <= time.monotonic():
            self._items.pop(key, None)
            return None
        return value

    async def set(self, key: str, value: str, ttl_seconds: int = 3600) -> None:
        self._items[key] = (value, time.monotonic() + ttl_seconds)


class RedisIdempotencyStore:
    """Redis 幂等缓存；客户端可注入用于测试，``from_url`` 延迟导入 redis。"""

    def __init__(self, client: Any) -> None:
        self._client = client

    @classmethod
    async def from_url(cls, url: str) -> RedisIdempotencyStore:
        module = importlib.import_module("redis.asyncio")
        client = module.from_url(url, decode_responses=True)
        await client.ping()
        return cls(client)

    async def get(self, key: str) -> str | None:
        value = await self._client.get(key)
        return str(value) if value is not None else None

    async def set(self, key: str, value: str, ttl_seconds: int = 3600) -> None:
        await self._client.set(key, value, ex=ttl_seconds)

    async def aclose(self) -> None:
        close = getattr(self._client, "aclose", None)
        if close is not None:
            await close()


@dataclass(frozen=True)
class UsageRecord:
    """一次模型调用的账目。"""

    request_id: str
    session_id: str | None
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_tokens: int = 0
    cost: float | None = None
    currency: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now().astimezone().isoformat())
    endpoint: str = "/v1/chat/stream"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class UsageLedger(Protocol):
    """用量台账。"""

    async def record(self, entry: UsageRecord) -> None: ...

    async def recent(self, limit: int = 20) -> list[UsageRecord]: ...


class MemoryUsageLedger:
    """进程内用量台账。"""

    def __init__(self) -> None:
        self.entries: list[UsageRecord] = []

    async def record(self, entry: UsageRecord) -> None:
        self.entries.append(entry)

    async def recent(self, limit: int = 20) -> list[UsageRecord]:
        return self.entries[-limit:]


class MySQLUsageLedger:
    """MySQL 用量台账；``pool`` 可注入，``connect`` 延迟导入 aiomysql。"""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS usage_ledger (
        request_id VARCHAR(64) PRIMARY KEY,
        session_id VARCHAR(128) NULL,
        endpoint VARCHAR(64) NOT NULL,
        model VARCHAR(200) NOT NULL,
        prompt_tokens INT NOT NULL,
        completion_tokens INT NOT NULL,
        total_tokens INT NOT NULL,
        cached_tokens INT NOT NULL,
        cost DOUBLE NULL,
        currency VARCHAR(16) NULL,
        created_at VARCHAR(40) NOT NULL
    )
    """

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @classmethod
    async def connect(
        cls,
        *,
        host: str,
        port: int = 3306,
        user: str,
        password: str,
        database: str,
    ) -> MySQLUsageLedger:
        module = importlib.import_module("aiomysql")
        pool = await module.create_pool(
            host=host,
            port=port,
            user=user,
            password=password,
            db=database,
            autocommit=True,
            charset="utf8mb4",
        )
        ledger = cls(pool)
        await ledger.ensure_schema()
        return ledger

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as conn, conn.cursor() as cursor:
            await cursor.execute(self.SCHEMA)

    async def record(self, entry: UsageRecord) -> None:
        sql = (
            "INSERT INTO usage_ledger (request_id, session_id, endpoint, model, "
            "prompt_tokens, completion_tokens, total_tokens, cached_tokens, cost, currency, "
            "created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        )
        params = (
            entry.request_id,
            entry.session_id,
            entry.endpoint,
            entry.model,
            entry.prompt_tokens,
            entry.completion_tokens,
            entry.total_tokens,
            entry.cached_tokens,
            entry.cost,
            entry.currency,
            entry.created_at,
        )
        async with self._pool.acquire() as conn, conn.cursor() as cursor:
            await cursor.execute(sql, params)

    async def recent(self, limit: int = 20) -> list[UsageRecord]:
        sql = (
            "SELECT request_id, session_id, endpoint, model, prompt_tokens, completion_tokens, "
            "total_tokens, cached_tokens, cost, currency, created_at "
            "FROM usage_ledger ORDER BY created_at DESC LIMIT %s"
        )
        async with self._pool.acquire() as conn, conn.cursor() as cursor:
            await cursor.execute(sql, (limit,))
            rows = await cursor.fetchall()
        return [
            UsageRecord(
                request_id=str(row[0]),
                session_id=str(row[1]) if row[1] is not None else None,
                endpoint=str(row[2]),
                model=str(row[3]),
                prompt_tokens=int(row[4]),
                completion_tokens=int(row[5]),
                total_tokens=int(row[6]),
                cached_tokens=int(row[7]),
                cost=float(row[8]) if row[8] is not None else None,
                currency=str(row[9]) if row[9] is not None else None,
                created_at=str(row[10]),
            )
            for row in rows
        ]

    async def aclose(self) -> None:
        self._pool.close()
        await self._pool.wait_closed()


def dumps_result(result: dict[str, Any]) -> str:
    """幂等缓存里保存的 JSON 字符串。"""
    return json.dumps(result, ensure_ascii=False)
