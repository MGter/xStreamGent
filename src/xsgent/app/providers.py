"""模型来源的应用服务：设置界面（TUI、Web）与命令（/providers、/doctor）共用。

- ``provider_rows``：给界面的只读视图，不含密钥；
- ``parse_providers`` / ``apply_providers``：校验界面交回的整张表、保存、得到新的设置；
- ``fetch_models``：向一个来源要模型列表；
- ``test_provider``：连通性测试——列模型，再用真正的适配器说一句话。

密钥只写不读：界面拿到的是有没有、以及打了码的预览；保存时密钥留空表示沿用原来的。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import SecretStr

from xsgent import model_catalog
from xsgent.config import (
    API_DEFAULT_BASE_URLS,
    API_KINDS,
    API_LABELS,
    DEFAULT_PROVIDER_ID,
    ProviderConfig,
    Settings,
    build_provider,
    default_provider,
    merge_providers,
    qualify_model,
    save_providers,
    secret_preview,
)
from xsgent.llm import LLM, LLMError, ReasoningDelta, TextDelta
from xsgent.model_catalog import ModelListError

LIST_TIMEOUT_SECONDS = 20.0
CHAT_TIMEOUT_SECONDS = 40.0
_PING = "Reply with the single word: pong"
# 表单里的键（界面用驼峰）→ 配置里的键
_FORM_KEYS = {
    "id": "id",
    "name": "name",
    "api": "api",
    "baseUrl": "base_url",
    "apiKey": "api_key",
    "apiKeyEnv": "api_key_env",
    "models": "models",
    "maxOutputTokens": "max_output_tokens",
    "reasoningOffValue": "reasoning_off_value",
    "proxyMode": "proxy_mode",
    "proxy": "proxy",
    "enabled": "enabled",
}


PROVIDER_PRESETS: tuple[dict[str, str], ...] = (
    {
        "id": "google-ai-studio",
        "label": "Google AI Studio",
        "api": "gemini",
        "baseUrl": "https://generativelanguage.googleapis.com/v1beta",
        "proxyMode": "inherit",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "api": "openai-chat",
        "baseUrl": "https://api.deepseek.com",
        "proxyMode": "inherit",
    },
    {
        "id": "kimi",
        "label": "Kimi (Moonshot)",
        "api": "openai-chat",
        "baseUrl": "https://api.moonshot.cn/v1",
        "proxyMode": "inherit",
    },
    {
        "id": "glm",
        "label": "GLM (智谱)",
        "api": "openai-chat",
        "baseUrl": "https://open.bigmodel.cn/api/paas/v4",
        "proxyMode": "inherit",
    },
    {
        "id": "opencode-go",
        "label": "OpenCode Go",
        "api": "openai-chat",
        "baseUrl": "https://opencode.ai/inference/go/openai/v1",
        "proxyMode": "inherit",
    },
    {
        "id": "command-code",
        "label": "Command Code",
        "api": "openai-chat",
        "baseUrl": "https://api.commandcode.ai/provider/v1",
        "proxyMode": "inherit",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "api": "openai-chat",
        "baseUrl": "https://openrouter.ai/api/v1",
        "proxyMode": "inherit",
    },
)


def api_kinds() -> list[dict[str, str]]:
    """界面下拉框里的接口形式：id、显示名与默认地址。"""
    return [
        {"id": kind, "label": API_LABELS[kind], "baseUrl": API_DEFAULT_BASE_URLS[kind]}
        for kind in API_KINDS
    ]


def provider_presets() -> list[dict[str, str]]:
    """常用平台快捷预设：点一下即可填入官方 Base URL、接口形式与建议代理模式。"""
    return [dict(item) for item in PROVIDER_PRESETS]


def key_preview(provider: ProviderConfig) -> str:
    """密钥的打码预览：前 5 后 4，中间至少藏 8 个字符，否则整串都是点。"""
    return secret_preview(provider.api_key)


def provider_row(provider: ProviderConfig) -> dict[str, Any]:
    return {
        "id": provider.id,
        "name": provider.name,
        "label": provider.label,
        "api": provider.api,
        "apiLabel": API_LABELS.get(provider.api, provider.api),
        "baseUrl": provider.base_url,
        "hasKey": provider.has_key,
        "keyPreview": key_preview(provider),
        "apiKeyEnv": provider.api_key_env or "",
        "models": list(provider.models),
        "available": len(model_catalog.provider_models(provider)),
        "maxOutputTokens": provider.max_output_tokens,
        "reasoningOffValue": provider.reasoning_off_value or "",
        "proxyMode": provider.proxy_mode,
        "proxy": provider.proxy or "",
        "enabled": provider.enabled,
        "source": provider.source,
        # 默认来源的地址在“模型”一栏里改；写在 config.toml 里的来源只能在文件里改
        "readonly": provider.id == DEFAULT_PROVIDER_ID or provider.source == "config",
    }


def provider_rows(settings: Settings) -> list[dict[str, Any]]:
    """全部来源：默认来源在前（没配密钥也列出，标明没有），然后是其余来源（含停用的）。"""
    return [
        provider_row(provider) for provider in (default_provider(settings), *settings.providers)
    ]


def parse_provider(
    data: Mapping[str, object], existing: Sequence[ProviderConfig]
) -> ProviderConfig:
    """界面表单的一条 → 来源；密钥留空时沿用 ``existing`` 里同 id 的。不合法抛 ValueError。"""
    fields = {target: data[key] for key, target in _FORM_KEYS.items() if key in data}
    provider = build_provider(fields, source="ui")
    if provider.api_key is None:
        previous = next((item for item in existing if item.id == provider.id), None)
        if previous is not None and previous.api_key is not None:
            provider = provider.model_copy(update={"api_key": previous.api_key})
    return provider


def parse_providers(
    items: object, existing: Sequence[ProviderConfig]
) -> tuple[ProviderConfig, ...]:
    """界面交回的整张表 → 由界面管理的来源；写在 config.toml 里的原样跳过。

    全部校验通过才返回：id 不能重复，没有密钥也没有密钥环境变量的启用来源不收。
    """
    if not isinstance(items, list):
        raise ValueError("模型来源必须是列表")
    fixed = {provider.id for provider in existing if provider.source == "config"}
    result: list[ProviderConfig] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("模型来源的每一项必须是表")
        if item.get("id") == DEFAULT_PROVIDER_ID or item.get("id") in fixed:
            continue
        provider = parse_provider(item, existing)
        if any(other.id == provider.id for other in result):
            raise ValueError(f"来源 id 重复：{provider.id}")
        if provider.enabled and not provider.has_key:
            raise ValueError(f"来源 {provider.id} 还没有填 API key（或密钥所在的环境变量名）")
        result.append(provider)
    return tuple(result)


def apply_providers(
    settings: Settings,
    managed: Sequence[ProviderConfig],
    *,
    api_key: SecretStr | None = None,
    api_key_name: str = "",
) -> Settings:
    """保存界面管理的来源，返回带上它们的新设置（config.toml 里的来源保持不变）。"""
    save_providers(managed, api_key=api_key, api_key_name=api_key_name)
    fixed = [provider for provider in settings.providers if provider.source == "config"]
    return settings.model_copy(update={"providers": merge_providers(fixed, managed)})


async def fetch_models(settings: Settings, provider: ProviderConfig) -> list[str]:
    """向来源要模型列表（更新缓存）；失败抛 ModelListError。"""
    return await asyncio.wait_for(
        model_catalog.fetch_provider_models(settings, provider), LIST_TIMEOUT_SECONDS
    )


@dataclass(frozen=True)
class ProviderTest:
    """连通性测试的结果；``steps`` 每一步一行，``summary`` 是一句话结论。"""

    ok: bool
    summary: str
    steps: tuple[str, ...]
    models: int | None = None  # 接口返回的模型数；没列成是 None
    latency_ms: int | None = None  # 首个回复到达的时间
    model: str | None = None  # 实际拿来对话的模型

    def payload(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "summary": self.summary,
            "steps": list(self.steps),
            "models": self.models,
            "latencyMs": self.latency_ms,
            "model": self.model,
        }


def _trial_settings(settings: Settings, provider: ProviderConfig, model: str) -> Settings:
    """只为这一次测试拼出的设置：带上正在测的来源（可以还没保存），不重试、不发思考强度。"""
    update: dict[str, Any] = {
        "model": qualify_model(provider, model, settings),
        "llm_max_retries": 0,
        "llm_timeout_seconds": int(CHAT_TIMEOUT_SECONDS),
        "reasoning_effort": None,
    }
    if provider.id == DEFAULT_PROVIDER_ID:
        update.update(api=provider.api, base_url=provider.base_url)
        if provider.api_key is not None:
            update["api_key"] = provider.api_key
        if provider.proxy_mode == "custom":
            update["proxy"] = provider.proxy
        elif provider.proxy_mode == "direct":
            update["proxy"] = None
    else:
        others = tuple(item for item in settings.providers if item.id != provider.id)
        update["providers"] = (*others, provider.model_copy(update={"enabled": True}))
    return settings.model_copy(update=update)


async def test_provider(
    settings: Settings, provider: ProviderConfig, model: str | None = None
) -> ProviderTest:
    """测试一个来源：先列模型，再用它的适配器说一句话。``provider`` 可以是还没保存的表单值。"""
    steps: list[str] = []
    listed: list[str] | None = None
    try:
        listed = await fetch_models(settings, provider)
        steps.append(f"✓ 模型列表：{len(listed)} 个")
    except ModelListError as exc:
        text = str(exc)
        if "不提供" in text:
            steps.append("– 接口不提供模型列表（不影响使用）")
        else:
            steps.append(f"✗ 模型列表：{text}")
            if "HTTP 401" in text or "HTTP 403" in text or "API key" in text or "密钥" in text:
                return ProviderTest(False, f"鉴权失败：{text}", tuple(steps))
    except TimeoutError:
        steps.append(f"✗ 模型列表：{LIST_TIMEOUT_SECONDS:.0f} 秒内没有响应")

    target = model or (provider.models[0] if provider.models else (listed[0] if listed else None))
    count = len(listed) if listed is not None else None
    if target is None:
        steps.append("– 对话：没有可测试的模型，请先填写一个模型名")
        ok = listed is not None
        summary = "能连上，但还不知道用哪个模型" if ok else "连不上，也没有可测试的模型"
        return ProviderTest(ok, summary, tuple(steps), count)

    llm = LLM(_trial_settings(settings, provider, target))
    started = time.monotonic()
    first: float | None = None
    try:
        async with asyncio.timeout(CHAT_TIMEOUT_SECONDS):
            async for event in llm.stream_turn([{"role": "user", "content": _PING}]):
                if first is None and isinstance(event, TextDelta | ReasoningDelta):
                    first = time.monotonic() - started
    except LLMError as exc:
        steps.append(f"✗ 对话（{target}）：{exc}")
        return ProviderTest(False, f"对话失败：{exc}", tuple(steps), count, model=target)
    except TimeoutError:
        steps.append(f"✗ 对话（{target}）：{CHAT_TIMEOUT_SECONDS:.0f} 秒内没有完成")
        return ProviderTest(False, "对话超时", tuple(steps), count, model=target)
    finally:
        await llm.aclose()
    total = time.monotonic() - started
    first = total if first is None else first
    steps.append(f"✓ 对话（{target}）：首个回复 {first:.1f} 秒，共 {total:.1f} 秒")
    return ProviderTest(
        True, f"连通正常，首个回复 {first:.1f} 秒", tuple(steps), count, int(first * 1000), target
    )


def describe_providers(settings: Settings) -> str:
    """``/providers`` 的输出：每个来源一行，说明接口形式、地址、密钥与模型数。"""
    lines = ["模型来源（模型全名是“来源 id/模型 id”，默认来源直接写模型名）："]
    for row in provider_rows(settings):
        state = "" if row["enabled"] else "（已停用）"
        key = "有密钥" if row["hasKey"] else "没有密钥"
        manual = f"手动指定 {len(row['models'])} 个模型" if row["models"] else "模型用接口返回的"
        lines.append(
            f"  {row['id']}{state} · {row['apiLabel']} · {row['baseUrl']} · {key} · "
            f"{manual}，可用 {row['available']} 个"
        )
    lines.append(
        "用 /providers test [id] 测试连通；添加或修改在设置的“模型来源”里，或写进 config.toml。"
    )
    return "\n".join(lines)
