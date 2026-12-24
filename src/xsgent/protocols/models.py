"""模型列表：四种接口各自的“列出可用模型”请求。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from xsgent.protocols._base import (
    Endpoint,
    ProtocolError,
    check_kind,
    models_url,
    request_headers,
)
from xsgent.protocols._http import error_message, get_json, new_client

if TYPE_CHECKING:
    import httpx2

MAX_MODELS = 500  # 防御异常巨大的列表
_MAX_PAGES = 20  # 翻页上限：服务端的游标实现有问题时不至于一直翻下去

# 常见接口返回的“上下文窗口（输入上限）”字段名，按精确程度排序
_CONTEXT_KEYS = (
    "max_input_tokens",
    "context_window",
    "context_length",
    "inputTokenLimit",
    "input_token_limit",
    "max_model_len",
    "max_context_length",
    "max_context_tokens",
)
_OUTPUT_KEYS = (
    "max_output_tokens",
    "outputTokenLimit",
    "output_token_limit",
    "max_completion_tokens",
)


@dataclass(frozen=True)
class ModelInfo:
    """模型列表接口返回的单条模型元数据（只保留调度、上下文预算与识图能力需要的字段）。"""

    id: str
    context_window: int | None = None
    max_output_tokens: int | None = None
    reasoning_levels: tuple[str, ...] = ()
    supports_vision: bool | None = None
    input_modalities: tuple[str, ...] = ()


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _read_field(raw: Any, key: str) -> Any:
    if isinstance(raw, dict):
        return raw.get(key)
    value = getattr(raw, key, None)
    if value is not None:
        return value
    extra = getattr(raw, "model_extra", None)
    if isinstance(extra, dict):
        return extra.get(key)
    return None


def _extract_reasoning_levels(raw: Any) -> tuple[str, ...]:
    levels: list[str] = []
    direct = _read_field(raw, "reasoning_levels")
    if isinstance(direct, list):
        for item in direct:
            if isinstance(item, str) and item.strip():
                levels.append(item.strip().lower())
    if not levels:
        supported = _read_field(raw, "supported_reasoning_levels")
        if isinstance(supported, list):
            for item in supported:
                if isinstance(item, dict) and isinstance(item.get("effort"), str):
                    effort = item["effort"].strip().lower()
                    if effort:
                        levels.append(effort)
    return tuple(dict.fromkeys(levels))


def _extract_modalities_and_vision(raw: Any) -> tuple[bool | None, tuple[str, ...]]:
    """从各家 /models 响应中尽量识别输入模态与识图能力；未提供时返回 (None, ())。"""
    modalities: list[str] = []

    def add_modalities(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    modalities.append(item.strip().lower())

    add_modalities(_read_field(raw, "input_modalities"))
    raw_modalities = _read_field(raw, "modalities")
    if isinstance(raw_modalities, list):
        add_modalities(raw_modalities)
    elif isinstance(raw_modalities, dict):
        add_modalities(raw_modalities.get("input"))
    architecture = _read_field(raw, "architecture")
    if isinstance(architecture, dict):
        add_modalities(architecture.get("input_modalities"))
        modality_str = architecture.get("modality")
        if isinstance(modality_str, str) and "->" in modality_str:
            input_side = modality_str.split("->", 1)[0].lower()
            for token in input_side.replace(",", "+").split("+"):
                cleaned = token.strip()
                if cleaned:
                    modalities.append(cleaned)
    deduped = tuple(dict.fromkeys(modalities))

    for key in ("supports_vision", "supports_images", "supports_image_input", "vision"):
        flag = _read_field(raw, key)
        if isinstance(flag, bool):
            return flag, deduped

    capabilities = _read_field(raw, "capabilities")
    if isinstance(capabilities, dict):
        for key in ("vision", "images", "image_input", "supports_vision"):
            val = capabilities.get(key)
            if isinstance(val, bool):
                return val, deduped
            if isinstance(val, dict) and isinstance(val.get("supported"), bool):
                return val["supported"], deduped
    elif isinstance(capabilities, list):
        lowered = {str(item).strip().lower() for item in capabilities if isinstance(item, str)}
        if lowered & {"vision", "image", "images", "image_input", "multimodal"}:
            return True, deduped

    if deduped:
        return ("image" in deduped or "vision" in deduped), deduped
    return None, ()


def extract_model_info(raw: Any, *, model_id: str | None = None) -> ModelInfo | None:
    """从单条模型对象（dict / OpenAI SDK Model / SimpleNamespace）提取 id 与上下文信息。"""
    resolved_id = model_id
    if resolved_id is None:
        candidate = (
            raw if isinstance(raw, str) else (_read_field(raw, "id") or _read_field(raw, "name"))
        )
        if not isinstance(candidate, str):
            return None
        resolved_id = candidate
    cleaned = resolved_id.strip()
    if not cleaned:
        return None
    if isinstance(raw, str):
        return ModelInfo(id=cleaned)

    context_window: int | None = None
    for key in _CONTEXT_KEYS:
        context_window = _positive_int(_read_field(raw, key))
        if context_window is not None:
            break
    if context_window is None:
        top_provider = _read_field(raw, "top_provider")
        if isinstance(top_provider, dict):
            context_window = _positive_int(top_provider.get("context_length"))

    max_output_tokens: int | None = None
    for key in _OUTPUT_KEYS:
        max_output_tokens = _positive_int(_read_field(raw, key))
        if max_output_tokens is not None:
            break
    if max_output_tokens is None:
        top_provider = _read_field(raw, "top_provider")
        if isinstance(top_provider, dict):
            max_output_tokens = _positive_int(top_provider.get("max_completion_tokens"))

    supports_vision, input_modalities = _extract_modalities_and_vision(raw)
    return ModelInfo(
        id=cleaned,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        reasoning_levels=_extract_reasoning_levels(raw),
        supports_vision=supports_vision,
        input_modalities=input_modalities,
    )


class _Collected:
    """按接口返回的顺序收集模型元数据：去掉空白与重复，满 MAX_MODELS 个为止。"""

    def __init__(self) -> None:
        self.items: list[ModelInfo] = []
        self._seen: set[str] = set()

    @property
    def full(self) -> bool:
        return len(self.items) >= MAX_MODELS

    def add(self, raw: Any, *, model_id: str | None = None) -> None:
        if self.full:
            return
        info = extract_model_info(raw, model_id=model_id)
        if info is not None and info.id not in self._seen:
            self._seen.add(info.id)
            self.items.append(info)


def _unrecognized(data: Any) -> ProtocolError:
    """返回了 JSON、但里面找不到模型列表：多半是包在 200 里的错误，或者地址填错了。"""
    detail = error_message(json.dumps(data, ensure_ascii=False))
    return ProtocolError(f"模型列表接口返回了无法识别的内容：{detail}")


async def _fetch(client: httpx2.AsyncClient, endpoint: Endpoint, params: dict[str, str]) -> Any:
    return await get_json(
        client,
        endpoint,
        models_url(endpoint.api, endpoint.base_url),
        headers=request_headers(endpoint, json_body=False),
        params=params or None,
    )


async def _openai_models(client: httpx2.AsyncClient, endpoint: Endpoint) -> list[ModelInfo]:
    """OpenAI 及各种兼容网关。

    接受 ``{"data": [{"id"}]}``、裸列表，或 ``{"models": [{"id" | "name"}]}`` 三种形状。
    """
    data = await _fetch(client, endpoint, {})
    items: Any = data
    if isinstance(data, dict):
        items = data.get("data") if isinstance(data.get("data"), list) else data.get("models")
    if not isinstance(items, list):
        raise _unrecognized(data)
    collected = _Collected()
    for item in items:
        collected.add(item)
    return collected.items


async def _anthropic_models(client: httpx2.AsyncClient, endpoint: Endpoint) -> list[ModelInfo]:
    """Anthropic：``data[].id``，has_more 为真时用 after_id=last_id 取下一页。"""
    collected = _Collected()
    params = {"limit": "1000"}
    cursors: set[str] = set()
    for _ in range(_MAX_PAGES):
        page = await _fetch(client, endpoint, params)
        items = page.get("data") if isinstance(page, dict) else None
        if not isinstance(items, list):
            raise _unrecognized(page)
        last_id = ""
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                collected.add(item, model_id=item["id"])
                last_id = item["id"]
        if isinstance(page.get("last_id"), str) and page["last_id"]:
            last_id = page["last_id"]
        if not page.get("has_more") or not last_id or last_id in cursors or collected.full:
            break
        cursors.add(last_id)
        params = {"limit": "1000", "after_id": last_id}
    return collected.items


async def _gemini_models(client: httpx2.AsyncClient, endpoint: Endpoint) -> list[ModelInfo]:
    """Gemini：``models[].name`` 去掉 ``models/`` 前缀，只留能对话的，按 nextPageToken 翻页。"""
    collected = _Collected()
    params = {"pageSize": "1000"}
    tokens: set[str] = set()
    for _ in range(_MAX_PAGES):
        page = await _fetch(client, endpoint, params)
        items = page.get("models") if isinstance(page, dict) else None
        if not isinstance(items, list):
            if isinstance(page, dict) and not page:  # 没有任何模型时返回空对象
                break
            raise _unrecognized(page)
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            methods = item.get("supportedGenerationMethods")
            if isinstance(methods, list) and "generateContent" not in methods:
                continue  # 向量、图像等不能用来对话的模型
            collected.add(item, model_id=item["name"].removeprefix("models/"))
        token = page.get("nextPageToken")
        if not isinstance(token, str) or not token or token in tokens or collected.full:
            break
        tokens.add(token)
        params = {"pageSize": "1000", "pageToken": token}
    return collected.items


_FETCHERS: dict[str, Callable[[httpx2.AsyncClient, Endpoint], Awaitable[list[ModelInfo]]]] = {
    "openai-chat": _openai_models,
    "openai-responses": _openai_models,
    "anthropic": _anthropic_models,
    "gemini": _gemini_models,
}


async def list_model_info(
    endpoint: Endpoint, *, client: httpx2.AsyncClient | None = None
) -> list[ModelInfo]:
    """列出这个接口上可用的模型元数据：去重、按 id 不区分大小写排序，最多 500 个。"""
    check_kind(endpoint.api)
    fetch = _FETCHERS[endpoint.api]
    http = client if client is not None else new_client(endpoint)
    try:
        items = await fetch(http, endpoint)
    finally:
        if client is None:
            await http.aclose()
    return sorted(items, key=lambda info: info.id.casefold())


async def list_models(endpoint: Endpoint, *, client: httpx2.AsyncClient | None = None) -> list[str]:
    """列出这个接口上可用的模型 id：去重、不区分大小写排序，最多 500 个。

    四种接口都支持；失败抛 ProtocolError（例如接口不提供模型列表时是 404）。
    client 供测试注入；不传时按 endpoint 的代理与超时临时创建一个，用完关闭。
    """
    return [info.id for info in await list_model_info(endpoint, client=client)]
