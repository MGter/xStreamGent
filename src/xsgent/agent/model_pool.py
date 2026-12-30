"""委派树内按 (模型名, 思考强度) 复用 LLM 客户端的资源池（PR-1b，从 loop.py 归位）。"""

from __future__ import annotations

from collections.abc import Callable

from xsgent.llm import LLM


class ModelPool:
    """委派树内按 (模型名, 思考强度) 复用 LLM 客户端；默认组合直接复用根会话客户端。

    只有通过工厂创建的额外客户端归池管理，`aclose()` 时统一关闭；
    根会话自己的客户端仍由创建者（CLI 回合函数）关闭。
    """

    def __init__(
        self,
        factory: Callable[[str], LLM] | None = None,
        *,
        default_model: str | None,
        default_llm: LLM,
        default_effort: str | None = None,
        effort_factory: Callable[[str, str | None], LLM] | None = None,
    ) -> None:
        self._factory = factory
        self._effort_factory = effort_factory
        self._default_model = default_model
        self._default_effort = default_effort
        self._default_llm = default_llm
        self._clients: dict[tuple[str, str | None], LLM] = {}

    def update_default_effort(self, effort: str | None) -> None:
        """主客户端即时切换思考强度后同步默认强度标签，避免池内命中旧档位。"""
        self._default_effort = effort

    def client_for(self, model: str | None, *, reasoning_effort: str | None = None) -> LLM:
        """取某个 (模型, 思考强度) 的客户端：与根会话一致则复用主客户端，其余按需创建并缓存。"""
        target_model = model if model is not None else self._default_model
        if target_model is None or (
            target_model == self._default_model and reasoning_effort == self._default_effort
        ):
            return self._default_llm
        key = (target_model, reasoning_effort)
        client = self._clients.get(key)
        if client is None:
            if self._effort_factory is not None:
                client = self._effort_factory(target_model, reasoning_effort)
            elif self._factory is not None:
                if target_model == self._default_model:
                    return self._default_llm
                client = self._factory(target_model)
            else:
                raise RuntimeError("没有配置模型客户端工厂")
            self._clients[key] = client
        return client

    async def aclose(self) -> None:
        """关闭所有由工厂创建的额外模型客户端（不动主客户端）。"""
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            await client.aclose()
