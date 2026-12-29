"""Web E2E 独立测试夹具与确定性假模型（0038 W2-A0/A1/A2）。

仅替换模型边界（通过向真实 `run_agent_turn` 传入 `llm_cls`），保留完整 Hub、
ApprovalService、AskService、ToolRegistry、SessionStore、WebRenderer 与 Starlette 路由。
禁止接触用户真实 HOME 或发起任何外部网络请求。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn

from xsgent.agent.session import SessionStore
from xsgent.app import turns as turns_mod
from xsgent.config import Settings
from xsgent.llm import (
    AssistantTurn,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)
from xsgent.web import hub as hub_module
from xsgent.web.server import create_app


@dataclass
class ScriptedStep:
    """单次模型调用的确定性脚本行为。"""

    chunks: tuple[str, ...] = ()
    tool_calls: tuple[ToolCall, ...] = ()
    wait_before_complete: threading.Event | None = None
    on_started: threading.Event | None = None
    chunk_delay_s: float = 0.01
    usage: TokenUsage = field(
        default_factory=lambda: TokenUsage(
            prompt_tokens=120, completion_tokens=32, total_tokens=152
        )
    )


class ScriptedE2ELLM:
    """线程安全、支持异步取消与 barrier 同步的确定性假模型客户端。"""

    def __init__(
        self,
        script_fn: Callable[[list[dict[str, Any]], int], ScriptedStep],
        *,
        model: str = "e2e-fake-model",
    ) -> None:
        self._script_fn = script_fn
        self.model_name = model
        self.context_window = 128_000
        self.output_token_reserve = 1024
        self._call_index = 0

    async def stream_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> AsyncIterator[TextDelta | TurnComplete]:
        del tools
        idx = self._call_index
        self._call_index += 1
        step = self._script_fn(messages, idx)
        if step.on_started is not None:
            step.on_started.set()
        content_parts: list[str] = []
        for chunk in step.chunks:
            content_parts.append(chunk)
            yield TextDelta(text=chunk)
            if step.chunk_delay_s > 0:
                await asyncio.sleep(step.chunk_delay_s)
        if step.wait_before_complete is not None:
            while not step.wait_before_complete.is_set():
                await asyncio.sleep(0.02)
        yield TurnComplete(
            turn=AssistantTurn(
                content="".join(content_parts),
                tool_calls=list(step.tool_calls),
            ),
            usage=step.usage,
            finish_reason="tool_calls" if step.tool_calls else "stop",
        )

    async def aclose(self) -> None:
        return None


def make_scripted_llm_factory(
    script_fn: Callable[[list[dict[str, Any]], int], ScriptedStep],
) -> Callable[..., ScriptedE2ELLM]:
    """构造可传给 `run_agent_turn(..., llm_cls=...)` 的假模型工厂。"""

    def _factory(*_args: Any, **kwargs: Any) -> ScriptedE2ELLM:
        model = str(kwargs.get("model") or "e2e-fake-model")
        return ScriptedE2ELLM(script_fn, model=model)

    return _factory


def _bind_loopback_socket() -> tuple[socket.socket, int]:
    """先显式绑定回环套接字，避免探测空闲端口后二次 bind 竞态。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    port = int(sock.getsockname()[1])
    return sock, port


class LiveWebE2EServer:
    """运行真实 Hub + Starlette + Uvicorn 的隔离测试服务端。"""

    def __init__(
        self,
        tmp_path: Path,
        *,
        script_fn: Callable[[list[dict[str, Any]], int], ScriptedStep] | None = None,
        token: str = "e2e-smoke-token",
    ) -> None:
        self.root = tmp_path / "workspace"
        self.root.mkdir(parents=True, exist_ok=True)
        self.home = tmp_path / "xsgent_home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.sessions_dir = self.home / "sessions"
        self.token = token
        self.store = SessionStore(self.sessions_dir)
        self.settings = Settings(
            api_key="e2e-fake-key",  # type: ignore[arg-type]
            model="e2e-fake-model",
            base_url="http://127.0.0.1:1/v1",
            suggest_next=False,
            checkpoints=False,
        )
        self.hub = hub_module.Hub(settings=self.settings, root=self.root, store=self.store)
        self.app = create_app(self.hub, self.token)
        self._script_fn = script_fn
        self._orig_run_turn: Any = None
        self._orig_refresh: Any = None
        self._sock: socket.socket | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        async def _no_catalog(*_args: Any, **_kwargs: Any) -> None:
            return None

        self._orig_refresh = hub_module.model_catalog.refresh_in_background
        hub_module.model_catalog.refresh_in_background = _no_catalog  # type: ignore[assignment]
        if self._script_fn is not None:
            factory = make_scripted_llm_factory(self._script_fn)
            orig = turns_mod.run_agent_turn
            self._orig_run_turn = hub_module._run_agent_turn

            async def _wrapped_turn(*args: Any, **kwargs: Any) -> Any:
                kwargs.setdefault("llm_cls", factory)
                return await orig(*args, **kwargs)

            hub_module._run_agent_turn = _wrapped_turn  # type: ignore[assignment]

        try:
            self._sock, self.port = _bind_loopback_socket()
        except BaseException:
            self.stop()
            raise
        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="error",
        )
        self._server = uvicorn.Server(config)

        async def _serve() -> None:
            assert self._server is not None and self._sock is not None
            self._loop = asyncio.get_running_loop()
            await self._server.serve(sockets=[self._sock])

        def _run() -> None:
            asyncio.run(_serve())

        self._thread = threading.Thread(target=_run, daemon=True, name="web-e2e-uvicorn")
        self._thread.start()

        deadline = time.monotonic() + 10.0
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        if not self._server.started:
            self.stop()
            raise RuntimeError("Web E2E 本地服务未能在 10s 内启动")

    def running_views(self) -> list[str]:
        async def _read() -> list[str]:
            return [v.session.id for v in self.hub.views.values() if v.task and not v.task.done()]

        if self._loop is None:
            raise RuntimeError("E2E server loop is unavailable")
        return asyncio.run_coroutine_threadsafe(_read(), self._loop).result(timeout=5)

    def stop(self) -> None:
        try:
            if self._server is not None:
                self._server.should_exit = True
            if self._thread is not None:
                self._thread.join(timeout=8.0)
                if self._thread.is_alive():
                    raise RuntimeError("Web E2E Uvicorn 线程未能在 8s 内退出")
        finally:
            if self._sock is not None:
                with contextlib.suppress(OSError):
                    self._sock.close()
                self._sock = None
            if self._orig_run_turn is not None:
                hub_module._run_agent_turn = self._orig_run_turn
                self._orig_run_turn = None
            if self._orig_refresh is not None:
                hub_module.model_catalog.refresh_in_background = self._orig_refresh
                self._orig_refresh = None


def make_tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> ToolCall:
    """构造供确定性假模型返回的 ToolCall。"""
    return ToolCall(id=call_id, name=name, arguments=json.dumps(arguments, ensure_ascii=False))
