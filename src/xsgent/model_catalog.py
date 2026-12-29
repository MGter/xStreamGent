"""模型目录：向每个模型来源要它的模型列表，汇总成一份可选模型。

用途：设置页的模型下拉框、``/model`` 的补全与列表。默认来源（顶层 base_url）走
OpenAI 兼容的 ``GET {base_url}/models``；其余来源按各自的接口形式请求（见
``xsgent.protocols.list_models``）。结果缓存到 ``~/.xsgent/cache/models.json``，下次打开先用
缓存秒出，再在后台刷新；接口不提供列表或请求失败时，调用方退回手动填写，不影响使用。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from xsgent.config import (
    DEFAULT_COMPACT_KEEP_TOKENS,
    DEFAULT_MAX_CONTEXT_TOKENS,
    DEFAULT_PROVIDER_ID,
    REASONING_EFFORTS,
    ConfigError,
    ModelContextProfile,
    ProviderConfig,
    Settings,
    all_providers,
    provider_api_key,
    qualify_model,
    resolve_model,
    xsgent_home,
)
from xsgent.context_policy import ContextRatioProfile
from xsgent.logs import get_logger

if TYPE_CHECKING:
    from openai import AsyncOpenAI

_log = get_logger(__name__)
_TIMEOUT_SECONDS = 15.0
_MAX_MODELS = 500  # 防御异常巨大的列表


@dataclass(frozen=True)
class ModelLimits:
    """单个模型的容量与能力元数据（来自 /models 响应，可部分缺失）。"""

    context_window: int | None = None
    max_output_tokens: int | None = None
    reasoning_levels: tuple[str, ...] = ()
    supports_vision: bool | None = None
    input_modalities: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.context_window is not None:
            payload["context_window"] = self.context_window
        if self.max_output_tokens is not None:
            payload["max_output_tokens"] = self.max_output_tokens
        if self.reasoning_levels:
            payload["reasoning_levels"] = list(self.reasoning_levels)
        if self.supports_vision is not None:
            payload["supports_vision"] = self.supports_vision
        if self.input_modalities:
            payload["input_modalities"] = list(self.input_modalities)
        return payload

    @classmethod
    def from_dict(cls, raw: Any) -> ModelLimits | None:
        if not isinstance(raw, dict):
            return None
        ctx = raw.get("context_window")
        out = raw.get("max_output_tokens")
        levels_raw = raw.get("reasoning_levels")
        vision_raw = raw.get("supports_vision")
        modalities_raw = raw.get("input_modalities")
        context_window = (
            ctx if isinstance(ctx, int) and not isinstance(ctx, bool) and ctx > 0 else None
        )
        max_output = out if isinstance(out, int) and not isinstance(out, bool) and out > 0 else None
        levels = (
            tuple(s.strip().lower() for s in levels_raw if isinstance(s, str) and s.strip())
            if isinstance(levels_raw, list)
            else ()
        )
        supports_vision = vision_raw if isinstance(vision_raw, bool) else None
        input_modalities = (
            tuple(s.strip().lower() for s in modalities_raw if isinstance(s, str) and s.strip())
            if isinstance(modalities_raw, list)
            else ()
        )
        if (
            context_window is None
            and max_output is None
            and not levels
            and supports_vision is None
            and not input_modalities
        ):
            return None
        return cls(
            context_window=context_window,
            max_output_tokens=max_output,
            reasoning_levels=levels,
            supports_vision=supports_vision,
            input_modalities=input_modalities,
        )


# base_url → (获取时间, 模型列表)；进程内缓存，首次访问时从磁盘加载（保持元组形状向后兼容）。
# 记下对应的缓存文件：XSGENT_HOME 变了（测试、多配置）就重新加载
_memory: dict[str, tuple[float, list[str]]] | None = None
_memory_limits: dict[str, dict[str, ModelLimits]] = {}
_memory_has_limits: set[str] = set()
_memory_path: Path | None = None


class ModelListError(RuntimeError):
    """获取模型列表失败（已转换成面向用户的说明）。"""


def _cache_path() -> Path:
    return xsgent_home() / "cache" / "models.json"


def _normalize_url(base_url: str) -> str:
    return base_url.strip().rstrip("/")


def _load() -> dict[str, tuple[float, list[str]]]:
    global _memory, _memory_path
    path = _cache_path()
    if _memory is None or _memory_path != path:
        _memory = {}
        _memory_limits.clear()
        _memory_has_limits.clear()
        _memory_path = path
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict):
            for url, entry in data.items():
                if not isinstance(entry, dict):
                    continue
                models = entry.get("models")
                fetched = entry.get("fetched_at", 0)
                if isinstance(models, list) and all(isinstance(m, str) for m in models):
                    _memory[url] = (float(fetched or 0), list(models))
                    raw_limits = entry.get("limits")
                    if isinstance(raw_limits, dict):
                        _memory_has_limits.add(url)
                        limits: dict[str, ModelLimits] = {}
                        for model_id, item in raw_limits.items():
                            if not isinstance(model_id, str):
                                continue
                            parsed = ModelLimits.from_dict(item)
                            if parsed is not None:
                                limits[model_id] = parsed
                        _memory_limits[url] = limits
    return _memory


def _save() -> None:
    """原子写入缓存文件（先写临时文件再替换），写失败只记日志。"""
    data: dict[str, Any] = {}
    for url, (fetched, models) in _load().items():
        record: dict[str, Any] = {
            "fetched_at": fetched,
            "models": models,
            "limits": {
                model_id: lim.to_dict()
                for model_id, lim in sorted(_memory_limits.get(url, {}).items())
                if lim.to_dict()
            },
        }
        data[url] = record
    path = _cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".models-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            os.replace(temp, path)
        finally:
            Path(temp).unlink(missing_ok=True)
    except OSError as exc:
        _log.warning("写入模型列表缓存失败：%s", exc)


def cached_models(base_url: str) -> list[str]:
    """缓存里该 API 地址的模型列表（没有则为空）。"""
    entry = _load().get(_normalize_url(base_url))
    return list(entry[1]) if entry is not None else []


def cache_age(base_url: str) -> float | None:
    """缓存的年龄（秒）；没有缓存时为 None。"""
    entry = _load().get(_normalize_url(base_url))
    return None if entry is None else max(0.0, time.time() - entry[0])


_OPENAI_KINDS = ("openai-chat", "openai-responses")


def provider_cache_key(provider: ProviderConfig) -> str:
    """缓存里的键：两种 OpenAI 形式共用同一个列表接口，按地址记；其余带上接口形式。"""
    url = _normalize_url(provider.base_url)
    return url if provider.api in _OPENAI_KINDS else f"{provider.api}|{url}"


def provider_models(provider: ProviderConfig) -> list[str]:
    """这个来源的可用模型 id：手动指定的优先，否则是缓存的接口列表。"""
    if provider.models:
        return list(provider.models)
    entry = _load().get(provider_cache_key(provider))
    return list(entry[1]) if entry is not None else []


def model_limits(settings: Settings, model: str | None = None) -> ModelLimits | None:
    """从模型目录缓存查询某个模型的容量与能力元数据；未知时返回 None。"""
    _load()
    target = model or settings.model
    route = resolve_model(settings, target)
    limits = _memory_limits.get(provider_cache_key(route.provider))
    if not limits:
        return None
    return limits.get(route.model)


def model_context_window(settings: Settings, model: str | None = None) -> int | None:
    """查询模型目录里记录的上下文窗口（tokens）；未上报或未缓存时返回 None。"""
    limits = model_limits(settings, model)
    return limits.context_window if limits is not None else None


def model_context_profile(
    settings: Settings, model: str | None = None
) -> ModelContextProfile | None:
    target = model or settings.model
    route = resolve_model(settings, target)
    return (
        # Stable provider-id/model key wins even if a legacy alias also
        # exists. Provider display-name edits no longer retarget a GUI profile.
        settings.model_context_profiles.get(f"{route.provider.id}/{route.model}")
        or settings.model_context_profiles.get(target)
        or settings.model_context_profiles.get(route.name)
    )


def model_context_ratios(
    settings: Settings, model: str | None = None
) -> ContextRatioProfile | None:
    profile = model_context_profile(settings, model)
    return (
        profile.ratios if profile and profile.ratios is not None else settings.context_ratio_profile
    )


def configured_context_budget(settings: Settings, model: str | None = None) -> tuple[int, str]:
    """用户选定的模型额度（未指定时 256000），非提供方容量声明。"""
    profile = model_context_profile(settings, model)
    explicit = (
        settings.max_context_tokens_explicit
        or settings.max_context_tokens != DEFAULT_MAX_CONTEXT_TOKENS
    )
    if profile is not None and profile.window_tokens is not None:
        budget, source = profile.window_tokens, "模型配置"
    elif explicit:
        budget, source = settings.max_context_tokens, "配置"
    else:
        budget, source = DEFAULT_MAX_CONTEXT_TOKENS, "默认"
    return budget, source


def effective_context_budget(settings: Settings, model: str | None = None) -> tuple[int, str]:
    budget, source = configured_context_budget(settings, model)
    window = model_context_window(settings, model)
    if window is not None and 0 < window < budget:
        return window, f"{source}（模型目录上限）"
    return budget, source


COMPACT_KEEP_RATIO = 0.15
MAX_AUTO_KEEP_TOKENS = 48_000
MIN_CALIBRATION_RATIO = 1.0
MAX_CALIBRATION_RATIO = 2.5
MAX_KEEP_TOKENS_RATIO = 0.25


def effective_keep_tokens(
    max_context_tokens: int,
    keep_tokens: int | None,
    *,
    calibration_ratio: float = 1.0,
) -> int:
    """计算压缩后保留的最近原文预算，始终限制在上下文预算的 1/4 内。"""
    cap = max(1, int(max_context_tokens * MAX_KEEP_TOKENS_RATIO))
    if keep_tokens is None:
        proportional = max(1, int(max_context_tokens * COMPACT_KEEP_RATIO))
        base = min(proportional, MAX_AUTO_KEEP_TOKENS, cap)
    else:
        base = max(0, min(keep_tokens, cap))
    ratio = min(max(calibration_ratio, MIN_CALIBRATION_RATIO), MAX_CALIBRATION_RATIO)
    return max(0, int(base / ratio))


def effective_compact_keep(
    settings: Settings, context_budget: int, model: str | None = None
) -> int:
    """决定生效的压缩保留原文量：显式配置用配置值，否则按上下文预算比例计算。"""
    explicit = (
        settings.compact_keep_tokens_explicit
        or settings.compact_keep_tokens != DEFAULT_COMPACT_KEEP_TOKENS
    )
    ratios = model_context_ratios(settings, model)
    keep = (
        settings.compact_keep_tokens
        if explicit
        else (
            int(context_budget * min(ratios.keep_recent_pct, ratios.max_keep_recent_pct) / 100)
            if ratios is not None
            else None
        )
    )
    return effective_keep_tokens(context_budget, keep)


_TEXT_ONLY_MODEL_RE = re.compile(
    r"(?:^|[/:_-])(?:"
    r"deepseek-(?:chat|reasoner|coder|r1|v3)(?:[/:_-]|$)"
    r"|gpt-3\.5"
    r"|o1-mini|o3-mini"
    r"|text-embedding|embedding"
    r")",
    re.IGNORECASE,
)
_VISION_MODEL_RE = re.compile(
    r"(?:^|[/:_-])(?:"
    r"gpt-4o|gpt-4\.1|gpt-4\.5|gpt-4-turbo|gpt-4-vision|gpt-5"
    r"|o1(?!-mini)|o3(?!-mini)|o4"
    r"|claude-(?:3|4)|claude-(?:sonnet|opus|haiku)-(?:4|3)"
    r"|gemini-(?:1\.5|2|3|4|flash|pro|omni)"
    r"|qwen.*vl|glm-4v|glm-4\.5v|pixtral|llava|internvl|minicpm-v"
    r"|deepseek-vl|kimi.*vl|doubao.*vision|grok-2-vision|grok-3|grok-4"
    r"|vl|vision|omni"
    r")(?:[/:_.-]|$)",
    re.IGNORECASE,
)


def model_supports_vision(settings: Settings, model: str | None = None) -> bool | None:
    """判断模型是否支持识图：返回 True / False / None（未知，不拦截请求）。

    优先级：
    1. ``[[model_picker]]`` 中用户显式配置的 ``vision``；
    2. ``/models`` 缓存上报的 ``supports_vision`` 或 ``input_modalities``；
    3. 保守的已知模型家族名称启发式；否则返回 None。
    """
    from xsgent.config import find_model_option

    target = model or settings.model
    route = resolve_model(settings, target)
    for candidate in dict.fromkeys((target, route.model)):
        option = find_model_option(settings, candidate)
        if option is not None and option.vision is not None:
            return option.vision
    limits = model_limits(settings, target)
    if limits is not None:
        if limits.supports_vision is not None:
            return limits.supports_vision
        if limits.input_modalities:
            return "image" in limits.input_modalities or "vision" in limits.input_modalities
    name = route.model
    if _TEXT_ONLY_MODEL_RE.search(name):
        return False
    if _VISION_MODEL_RE.search(name):
        return True
    return None


def model_reasoning_efforts(settings: Settings, model: str | None = None) -> tuple[str, ...]:
    """返回该模型支持的思考强度列表；模型目录未上报时返回全部已知档位。"""
    limits = model_limits(settings, model)
    if limits is not None and limits.reasoning_levels:
        known = tuple(
            dict.fromkeys(level for level in limits.reasoning_levels if level in REASONING_EFFORTS)
        )
        if known:
            return known
    return REASONING_EFFORTS


def has_model_reasoning_efforts(settings: Settings, model: str | None = None) -> bool:
    """模型目录是否明确上报了该模型的思考强度支持列表。"""
    limits = model_limits(settings, model)
    return bool(
        limits is not None and any(level in REASONING_EFFORTS for level in limits.reasoning_levels)
    )


def resolve_effective_effort(
    settings: Settings, model: str | None, requested: str | None
) -> tuple[str | None, str | None]:
    """按模型目录上报的能力校验思考强度；明确不支持时回退为 None（auto）并给出提示。"""
    if requested is None:
        return None, None
    if not has_model_reasoning_efforts(settings, model):
        return requested, None
    supported = model_reasoning_efforts(settings, model)
    if requested in supported:
        return requested, None
    target = model or settings.model
    notice = (
        f"模型 {target} 不支持思考强度 {requested}（支持：{' / '.join(supported)}），"
        "本次请求已自动回退为 auto。"
    )
    return None, notice


def compaction_reasoning_effort(
    settings: Settings, model: str | None = None, current_effort: str | None = None
) -> str | None:
    """为摘要压缩挑一个更轻快的思考强度；按 off→none→minimal→low 优先降级，仅选模型支持的档位。"""
    limits = model_limits(settings, model)
    if limits is None or not limits.reasoning_levels:
        return current_effort
    levels = set(limits.reasoning_levels)
    for candidate in ("off", "none", "minimal", "low"):
        if current_effort == candidate:
            return current_effort
        if candidate in levels:
            return candidate
    return current_effort


@dataclass(frozen=True)
class ModelGroup:
    """一个来源和它的模型：``models`` 的每一项是（全名, 模型 id）。"""

    provider: ProviderConfig
    models: tuple[tuple[str, str], ...]


def model_groups(settings: Settings) -> list[ModelGroup]:
    """按来源分组的全部可选模型（默认来源在前）；没有模型的来源也列出，方便提示去填。"""
    return [
        ModelGroup(
            provider,
            tuple(
                (qualify_model(provider, model, settings), model)
                for model in provider_models(provider)
            ),
        )
        for provider in all_providers(settings)
    ]


def model_choices(settings: Settings, base_url: str | None = None) -> list[str]:
    """可选模型的全名：[[model_picker]] 在前（保持配置顺序），然后是默认来源，再是其余来源。

    ``base_url`` 是设置页里正在编辑、还没保存的默认来源地址。
    """
    names = [option.model for option in settings.model_picker]
    names += cached_models(base_url or settings.base_url)
    for provider in settings.providers:
        if provider.enabled:
            names += [
                qualify_model(provider, model, settings) for model in provider_models(provider)
            ]
    return list(dict.fromkeys(names))


def _client(
    settings: Settings,
    base_url: str,
    proxy: str | None,
    *,
    trust_env: bool = True,
    api_key: str | None = None,
) -> AsyncOpenAI:
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient

    http_client = (
        DefaultAsyncHttpxClient(proxy=proxy, trust_env=trust_env)
        if proxy
        else (DefaultAsyncHttpxClient(trust_env=False) if not trust_env else None)
    )
    return AsyncOpenAI(
        api_key=settings.api_key.get_secret_value() if api_key is None else api_key,
        base_url=base_url,
        http_client=http_client,
        max_retries=0,
        timeout=_TIMEOUT_SECONDS,
    )


async def fetch_models(
    settings: Settings,
    *,
    base_url: str | None = None,
    proxy: str | None = None,
    trust_env: bool = True,
    api_key: str | None = None,
) -> list[str]:
    """请求 /models 并更新缓存；失败抛 ModelListError。

    base_url / proxy / api_key 默认取 settings 里的值；设置页传入正在编辑、尚未保存的值。
    """
    from openai import APIStatusError, OpenAIError

    from xsgent.protocols.models import extract_model_info

    url = _normalize_url(base_url or settings.base_url)
    proxy = settings.proxy if proxy is None else (proxy or None)
    started = time.monotonic()
    try:
        client = _client(settings, url, proxy, trust_env=trust_env, api_key=api_key)
    except Exception as exc:  # 代理缺协议头、端口不是数字等填写错误（类型随 HTTP 库而异）
        if isinstance(exc, OpenAIError) and "missing credentials" in str(exc).lower():
            raise ModelListError("缺少密钥，请在「设置 → 模型来源」填写 API Key 后重试") from exc
        raise ModelListError(f"API 地址或代理不合法：{exc}") from exc
    try:
        models: list[str] = []
        limits: dict[str, ModelLimits] = {}
        async for item in client.models.list():
            info = extract_model_info(item)
            if info is not None:
                models.append(info.id)
                lim = ModelLimits(
                    context_window=info.context_window,
                    max_output_tokens=info.max_output_tokens,
                    reasoning_levels=info.reasoning_levels,
                    supports_vision=info.supports_vision,
                    input_modalities=info.input_modalities,
                )
                if lim.to_dict():
                    limits[info.id] = lim
            if len(models) >= _MAX_MODELS:
                break
    except APIStatusError as exc:
        _log.warning("获取模型列表失败 url=%s HTTP %s", url, exc.status_code)
        if exc.status_code == 404:
            raise ModelListError("该接口不提供 /models，请手动输入模型名") from exc
        raise ModelListError(f"HTTP {exc.status_code}：{exc.message}") from exc
    except OpenAIError as exc:
        _log.warning("获取模型列表失败 url=%s：%s", url, exc)
        raise ModelListError(f"请求失败：{exc}") from exc
    finally:
        await client.close()
    models = sorted(set(models), key=str.casefold)
    _log.info(
        "获取模型列表 url=%s %d个（含容量信息%d个）耗时%.2fs",
        url,
        len(models),
        len(limits),
        time.monotonic() - started,
    )
    _load()[url] = (time.time(), models)
    _memory_limits[url] = limits
    _memory_has_limits.add(url)
    _save()
    return models


async def fetch_provider_models(
    settings: Settings, provider: ProviderConfig, *, proxy: str | None = None
) -> list[str]:
    """向一个来源要模型列表并更新缓存；失败抛 ModelListError。

    ``provider`` 可以是设置页里正在编辑、还没保存的值。
    """
    from xsgent.config import resolve_provider_proxy

    if proxy is None:
        resolved_proxy, trust_env = resolve_provider_proxy(settings, provider)
    else:
        resolved_proxy, trust_env = (proxy or None), True

    if provider.id == DEFAULT_PROVIDER_ID and provider.api in _OPENAI_KINDS:
        try:
            key = provider_api_key(provider)
        except ConfigError as exc:
            raise ModelListError(str(exc)) from exc
        return await fetch_models(
            settings,
            base_url=provider.base_url,
            proxy=resolved_proxy or "",
            trust_env=trust_env,
            api_key=key,
        )
    from xsgent import protocols

    try:
        key = provider_api_key(provider)
    except ConfigError as exc:
        raise ModelListError(str(exc)) from exc
    endpoint = protocols.Endpoint(
        api=provider.api,
        base_url=provider.base_url,
        api_key=key,
        proxy=resolved_proxy,
        trust_env=trust_env,
        timeout=_TIMEOUT_SECONDS,
        max_retries=0,
    )
    started = time.monotonic()
    try:
        infos = await protocols.list_model_info(endpoint)
    except protocols.ProtocolError as exc:
        _log.warning("获取模型列表失败 来源=%s：%s", provider.id, exc)
        if exc.status_code == 404:
            raise ModelListError("该接口不提供模型列表，请手动填写模型名") from exc
        raise ModelListError(str(exc)) from exc
    except Exception as exc:  # 地址、代理填错等（类型随 HTTP 库而异）
        raise ModelListError(f"请求失败：{exc}") from exc
    models = [info.id for info in infos]
    limits = {
        info.id: lim
        for info in infos
        if (
            lim := ModelLimits(
                context_window=info.context_window,
                max_output_tokens=info.max_output_tokens,
                reasoning_levels=info.reasoning_levels,
                supports_vision=info.supports_vision,
                input_modalities=info.input_modalities,
            )
        ).to_dict()
    }
    _log.info(
        "获取模型列表 来源=%s %d个（含容量信息%d个）耗时%.2fs",
        provider.id,
        len(models),
        len(limits),
        time.monotonic() - started,
    )
    key = provider_cache_key(provider)
    _load()[key] = (time.time(), models)
    _memory_limits[key] = limits
    _memory_has_limits.add(key)
    _save()
    return models


async def _refresh_quietly(settings: Settings, provider: ProviderConfig) -> None:
    try:
        await fetch_provider_models(settings, provider)
    except ModelListError:
        pass
    except Exception:  # 预取绝不能影响主流程
        _log.exception("后台刷新来源 %s 的模型列表时出现异常", provider.id)


async def refresh_in_background(settings: Settings, *, max_age: float = 600.0) -> list[str] | None:
    """缓存过期才刷新；任何失败只记日志、返回 None（用于启动时预取）。

    默认来源之外的来源同时各自刷新，互不影响；返回值仍是默认来源的列表。
    """

    def stale(key: str) -> bool:
        entry = _load().get(key)
        return entry is None or key not in _memory_has_limits or time.time() - entry[0] >= max_age

    others = [
        asyncio.ensure_future(_refresh_quietly(settings, provider))
        for provider in settings.providers
        if provider.enabled and not provider.models and stale(provider_cache_key(provider))
    ]
    try:
        if not settings.api_key.get_secret_value():
            return None
        default_key = _normalize_url(settings.base_url)
        if not stale(default_key):
            return cached_models(settings.base_url)
        try:
            return await fetch_models(settings)
        except ModelListError:
            return None
        except Exception:  # 预取绝不能影响主流程
            _log.exception("后台刷新模型列表时出现异常")
            return None
    finally:
        if others:
            await asyncio.gather(*others)
