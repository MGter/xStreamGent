"""统一原子设置校验与保存服务（TUI 与 Web 共用）。

两阶段提交：
1. **纯内存校验**（零磁盘写入）：完整校验基础设置、模型来源、显示名称、建议条数、
   子代理配置、专家、钩子、快捷键、停用 skill 等；任意一项失败立即抛 ``ValueError``，
   磁盘上任何文件都不会被创建或修改。
2. **原子写盘**：全部校验通过后，依次调用各模块已有的原子写函数（临时文件 + ``os.replace``）
   落盘，并返回更新后的 ``Settings`` / ``base`` 与合并后的快捷键表。
"""

from __future__ import annotations

import math
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import SecretStr

from xsgent import persona
from xsgent.app import providers as provider_service
from xsgent.app.preferences import edited_settings, load_tui_settings, save_settings
from xsgent.app.settings_cas import (
    read_settings_snapshot,
    run_settings_cas_transaction,
)
from xsgent.app.sources import (
    check_model_provider_references,
    redacted_search_sources_payload,
    validate_search_sources,
    validate_speech_sources,
)
from xsgent.app.view.keymap import DEFAULT_KEYS, load_keymap, save_keymap, validate_keymap
from xsgent.config import (
    API_KINDS,
    DEFAULT_PROVIDER_ID,
    DEFAULT_WEB_SEARCH_DIGEST_THRESHOLD_CHARS,
    DEFAULT_WEB_SEARCH_FETCH_MAX_CHARS,
    DEFAULT_WEB_SEARCH_MAX_INFLIGHT_ASYNC,
    DEFAULT_WEB_SEARCH_MAX_QUERIES,
    DEFAULT_WEB_SEARCH_MAX_RESULTS,
    DEFAULT_WEB_SEARCH_MODEL,
    DEFAULT_WEB_SEARCH_PROVIDER,
    DEFAULT_WEB_SEARCH_RPS,
    DEFAULT_WEB_SEARCH_TIMEOUT_SECONDS,
    MCP_SERVER_NAME_PATTERN,
    SUGGEST_COUNT_MAX,
    SUGGEST_COUNT_MIN,
    WEB_SEARCH_API_KEY_ENV,
    WEB_SEARCH_BASE_URL_ENV,
    WEB_SEARCH_DIGEST_ENV,
    WEB_SEARCH_DIGEST_THRESHOLD_ENV,
    WEB_SEARCH_ENABLED_ENV,
    WEB_SEARCH_FETCH_BASE_URL_ENV,
    WEB_SEARCH_FETCH_ENV,
    WEB_SEARCH_FETCH_MAX_CHARS_ENV,
    WEB_SEARCH_MAX_INFLIGHT_ASYNC_ENV,
    WEB_SEARCH_MAX_QUERIES_ENV,
    WEB_SEARCH_MAX_RESULTS_ENV,
    WEB_SEARCH_MAX_TOKENS_ENV,
    WEB_SEARCH_MAX_USES_ENV,
    WEB_SEARCH_MODEL_ENV,
    WEB_SEARCH_PROVIDER_ENV,
    WEB_SEARCH_PROVIDERS,
    WEB_SEARCH_RPS_ENV,
    WEB_SEARCH_SEND_ORIGINAL_QUESTION_ENV,
    WEB_SEARCH_SOURCE_ENV,
    WEB_SEARCH_TIMEOUT_ENV,
    AuxModelsConfig,
    ConfigError,
    OrchestrationConfig,
    PrivacyProxySettings,
    ProviderConfig,
    Settings,
    WebSearchConfig,
    config_path,
    default_provider,
    has_web_search_config_toml,
    has_web_search_sources_store,
    load_settings,
    load_speech_sources_store,
    load_web_search_sources_store,
    load_web_search_store,
    merge_providers,
    normalize_display_name,
    normalize_model_name,
    normalize_reasoning_effort,
    normalize_web_search_base,
    parse_model_context_profiles,
    parse_orchestration,
    parse_privacy_proxy,
    project_web_search_sources_store,
    read_web_search_toml,
    resolve_web_search_config,
    save_speech_sources_store,
    save_web_search_sources_store,
    save_web_search_store,
    search_origin,
    secret_preview,
)
from xsgent.extensions import features as feat
from xsgent.extensions.snapshot import normalize_workspace

_AUX_MODEL_KEYS = (
    "title",
    "suggest",
    "compaction",
    "judge",
    "instructions_clean",
    "web_digest",
    "auto_review",
)
_SENTINEL: Any = object()
_WEB_SEARCH_ENV_TUPLES = (
    WEB_SEARCH_PROVIDER_ENV,
    WEB_SEARCH_API_KEY_ENV,
    WEB_SEARCH_SOURCE_ENV,
    WEB_SEARCH_BASE_URL_ENV,
    WEB_SEARCH_FETCH_BASE_URL_ENV,
    WEB_SEARCH_MODEL_ENV,
    WEB_SEARCH_MAX_TOKENS_ENV,
    WEB_SEARCH_MAX_USES_ENV,
    WEB_SEARCH_MAX_RESULTS_ENV,
    WEB_SEARCH_MAX_QUERIES_ENV,
    WEB_SEARCH_RPS_ENV,
    WEB_SEARCH_SEND_ORIGINAL_QUESTION_ENV,
    WEB_SEARCH_FETCH_ENV,
    WEB_SEARCH_FETCH_MAX_CHARS_ENV,
    WEB_SEARCH_DIGEST_ENV,
    WEB_SEARCH_DIGEST_THRESHOLD_ENV,
    WEB_SEARCH_MAX_INFLIGHT_ASYNC_ENV,
    WEB_SEARCH_ENABLED_ENV,
    WEB_SEARCH_TIMEOUT_ENV,
)
_WEB_SEARCH_PROVIDER_KEY_ENVS: dict[str, tuple[str, ...]] = {
    "deepseek": ("DEEPSEEK_API_KEY",),
    "deepseek-official": ("DEEPSEEK_API_KEY",),
    "tavily": ("TAVILY_API_KEY",),
    "brave": ("BRAVE_SEARCH_API_KEY",),
    "serper": ("SERPER_API_KEY",),
    "searxng": (),
}


@dataclass(frozen=True)
class SettingsSaveRequest:
    """一次设置保存的完整输入（未传的可选字段保持原样、不写入对应文件）。"""

    base: Settings
    model: str | None
    base_url: str | None
    proxy: str | None
    judge_model: str | None
    user_name: str | None
    agent_name: str | None
    current: Settings | None = None
    api: Any = _SENTINEL
    reasoning_effort: Any = _SENTINEL
    reasoning_off_value: Any = _SENTINEL
    aux_models: Mapping[str, Any] | AuxModelsConfig | None = None
    additional_dirs: str | Sequence[str | Path] | None = None
    providers: Any = _SENTINEL
    provider_existing: Sequence[ProviderConfig] | None = None
    suggest_next: bool | None = None
    suggest_count: Any = _SENTINEL
    animate_status: bool | None = None
    subagent_model: Any = _SENTINEL
    subagent_reasoning_effort: Any = _SENTINEL
    subagent_timeout_seconds: Any = _SENTINEL
    max_subagent_depth: Any = _SENTINEL
    max_active_subagents: Any = _SENTINEL
    subagent_inherit_mcp: bool | None = None
    experts: Sequence[feat.ExpertConfig | Mapping[str, Any]] | None = None
    hooks: Sequence[feat.HookConfig | Mapping[str, Any]] | None = None
    keys: Mapping[str, str] | None = None
    disabled_skills: Iterable[str] | None = None
    soul: str | None = None
    user_profile: str | None = None
    api_key: str = field(default="", repr=False)
    api_key_name: str = ""
    web_search: Any = _SENTINEL
    speech_sources: Any = _SENTINEL
    search_sources: Any = _SENTINEL
    worktree_post_apply_cmd: Any = _SENTINEL
    policy_modes: Mapping[str, Any] | None = None
    model_context_profiles: Any = _SENTINEL
    orchestration_preset: Any = _SENTINEL
    privacy_proxy: Any = _SENTINEL
    env: Mapping[str, str] | None = None
    config_file_path: Path | None = None
    expected_revision: str | None = None
    operation_id: str | None = None
    request_payload: str | None = field(default=None, repr=False)
    refresh_persisted: bool = False
    extra_write: Callable[[], Any] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class SettingsSaveResult:
    """原子保存成功后的结果，供前端刷新内存状态与广播通知。"""

    settings: Settings
    base: Settings
    keys: dict[str, str]
    names_changed: bool
    refresh_models: bool
    settings_revision: str = ""
    deduplicated: bool = False


def _parse_int_range(
    value: Any,
    *,
    label: str,
    low: int,
    high: int,
    type_error: str,
    range_error: str,
) -> int:
    if isinstance(value, bool):
        raise ValueError(type_error)
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(type_error) from exc
    if not low <= parsed <= high:
        raise ValueError(range_error or f"{label}必须在 {low}-{high} 之间")
    return parsed


def _parse_additional_dirs(raw_dirs: str | Sequence[str | Path]) -> tuple[Path, ...]:
    if isinstance(raw_dirs, str):
        lines = [part.strip() for part in raw_dirs.splitlines() if part.strip()]
    elif isinstance(raw_dirs, (list, tuple)):
        lines = [str(part).strip() for part in raw_dirs if str(part).strip()]
    else:
        raise ValueError("额外工作区目录必须是字符串列表或换行分隔文本")
    parsed_dirs: list[Path] = []
    for item in lines:
        path = Path(os.path.abspath(os.path.expanduser(item)))
        if path not in parsed_dirs:
            parsed_dirs.append(path)
    return tuple(parsed_dirs)


def _parse_aux_models(
    base_aux: AuxModelsConfig, raw_aux: Mapping[str, Any] | AuxModelsConfig
) -> tuple[AuxModelsConfig, dict[str, str | None]]:
    if isinstance(raw_aux, AuxModelsConfig):
        updates = raw_aux.model_dump()
    elif isinstance(raw_aux, Mapping):
        updates = {key: raw_aux[key] for key in _AUX_MODEL_KEYS if key in raw_aux}
    else:
        raise ValueError("辅助模型配置必须是对象")
    aux_updates: dict[str, str | None] = {}
    for key, raw_val in updates.items():
        if raw_val is None or str(raw_val).strip() == "":
            aux_updates[key] = None
        else:
            aux_updates[key] = normalize_model_name(str(raw_val).strip(), f"aux_models.{key}")
    if not aux_updates:
        return base_aux, {}
    merged = base_aux.model_copy(update=aux_updates)
    return merged, aux_updates


def _validate_experts(
    items: Sequence[feat.ExpertConfig | Mapping[str, Any]],
) -> list[feat.ExpertConfig]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise ValueError("专家配置必须是列表")
    experts = [
        item if isinstance(item, feat.ExpertConfig) else feat.ExpertConfig.model_validate(item)
        for item in items
    ]
    feat.check_experts(experts)
    return experts


def _validate_hooks(
    items: Sequence[feat.HookConfig | Mapping[str, Any]],
) -> list[feat.HookConfig]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise ValueError("钩子配置必须是列表")
    hooks = [
        item if isinstance(item, feat.HookConfig) else feat.HookConfig.model_validate(item)
        for item in items
    ]
    feat.check_hooks(hooks)
    return hooks


def _validate_keys(raw_keys: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(raw_keys, Mapping):
        raise ValueError("快捷键设置不合法")
    merged = {**DEFAULT_KEYS, **raw_keys}
    for action_id, key in merged.items():
        if not isinstance(action_id, str) or not isinstance(key, str):
            raise ValueError("快捷键设置不合法")
    validate_keymap(merged)
    return merged


def _validate_disabled_skills(raw: Iterable[str]) -> set[str]:
    if isinstance(raw, (str, bytes)):
        raise ValueError("停用 skill 列表不合法")
    return {str(name) for name in raw}


def _ws_pick(raw: Mapping[str, Any], camel: str, snake: str) -> Any:
    if camel in raw:
        return raw[camel]
    if snake in raw:
        return raw[snake]
    return _SENTINEL


def _ws_bool(value: Any, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    raise ValueError(f"{label}必须是布尔值")


def _ws_float_range(value: Any, *, label: str, low: float, high: float) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label}必须是数字")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是数字") from exc
    if not math.isfinite(parsed) or not low < parsed <= high:
        raise ValueError(f"{label}必须大于 {low:g} 且不超过 {high:g}")
    return parsed


def _ws_url(value: Any, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{label}必须是字符串")
    cleaned = value.strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.port == 0
        or parsed.username is not None
        or any(ch.isspace() or ord(ch) < 32 for ch in cleaned)
    ):
        raise ValueError(f"{label}必须是有效的 http:// 或 https:// 地址")
    return cleaned.rstrip("/")


def _ws_env_has_config(env: Mapping[str, str]) -> bool:
    if any(env.get(name, "").strip() for names in _WEB_SEARCH_ENV_TUPLES for name in names):
        return True
    return any(
        env.get(name, "").strip()
        for names in _WEB_SEARCH_PROVIDER_KEY_ENVS.values()
        for name in names
    )


def _ws_key_source(
    *,
    env: Mapping[str, str],
    toml_cfg: Mapping[str, object] | None,
    store_cfg: Mapping[str, object],
    provider: str,
    source: str,
    current_ws: WebSearchConfig | None,
    providers: Sequence[ProviderConfig],
    default_api_key: str,
) -> str:
    if any(env.get(name, "").strip() for name in WEB_SEARCH_API_KEY_ENV):
        return "env"
    if not store_cfg.get("_v2_source") and any(
        env.get(name, "").strip() for name in _WEB_SEARCH_PROVIDER_KEY_ENVS.get(provider, ())
    ):
        return "env"
    if toml_cfg is not None:
        raw_key = toml_cfg.get("api_key")
        if isinstance(raw_key, str) and raw_key.strip():
            return "config.toml"
    else:
        raw_key = store_cfg.get("api_key")
        if isinstance(raw_key, str) and raw_key.strip():
            return "web-search.json"
    if source:
        if source == DEFAULT_PROVIDER_ID and default_api_key:
            return "source"
        match = next((item for item in providers if item.id == source), None)
        if match is not None and match.has_key:
            return "source"
    if current_ws is not None and current_ws.api_key and current_ws.api_key.get_secret_value():
        return "auto-deepseek"
    return ""


def web_search_settings_payload(
    settings: Settings,
    *,
    env: Mapping[str, str] | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """构建供设置界面展示的脱敏网页搜索配置（绝不回传明文 api_key）。"""
    eff_env = os.environ if env is None else env
    cfg_path = config_path() if path is None else path
    toml_cfg = read_web_search_toml(cfg_path)
    locked = toml_cfg is not None
    store_cfg = load_web_search_store()
    ws = settings.web_search
    env_configured = (
        any(
            (name.startswith("XSGENT_WEB_SEARCH_") or name == "DEEPSEEK_SEARCH_BASE_URL")
            and eff_env.get(name, "").strip()
            for name in eff_env
        )
        if store_cfg.get("_v2_source") and not locked else _ws_env_has_config(eff_env)
    )

    raw_source: Mapping[str, object] = toml_cfg if toml_cfg is not None else store_cfg
    raw_enabled = raw_source.get("enabled") if isinstance(raw_source, Mapping) else None
    enabled_val: bool | None
    if isinstance(raw_enabled, bool):
        enabled_val = raw_enabled
    else:
        enabled_val = None if ws is None and not locked and not store_cfg else (ws is not None)

    provider = (
        ws.provider
        if ws is not None
        else (
            str(raw_source.get("provider")).strip().lower()
            if isinstance(raw_source.get("provider"), str)
            and str(raw_source.get("provider")).strip()
            else DEFAULT_WEB_SEARCH_PROVIDER
        )
    )
    source = (
        (ws.source or "")
        if ws is not None
        else (
            str(raw_source.get("source")).strip()
            if isinstance(raw_source.get("source"), str)
            else ""
        )
    )
    model = (
        (ws.model or "")
        if ws is not None
        else (
            str(raw_source.get("model")).strip() if isinstance(raw_source.get("model"), str) else ""
        )
    )
    base_url = (
        ws.base_url
        if ws is not None
        else (
            str(raw_source.get("base_url")).strip()
            if isinstance(raw_source.get("base_url"), str)
            else ""
        )
    )
    fetch_base_url = (
        ws.fetch_base_url
        if ws is not None
        else (
            str(raw_source.get("fetch_base_url")).strip()
            if isinstance(raw_source.get("fetch_base_url"), str)
            else ""
        )
    )
    stored_key_raw = store_cfg.get("api_key")
    stored_key = stored_key_raw.strip() if isinstance(stored_key_raw, str) else ""
    effective_key = ws.api_key.get_secret_value() if ws is not None and ws.api_key else ""
    if not effective_key and not locked:
        effective_key = stored_key
    key_source = _ws_key_source(
        env=eff_env,
        toml_cfg=toml_cfg,
        store_cfg=store_cfg,
        provider=provider,
        source=source,
        current_ws=ws,
        providers=settings.providers,
        default_api_key=settings.api_key.get_secret_value(),
    )

    if locked:
        config_source = "config.toml"
    elif env_configured:
        config_source = "env"
    elif store_cfg:
        config_source = "web-search.json"
    elif ws is not None:
        config_source = "auto"
    else:
        config_source = "default"

    def _raw_int(key: str, default: int) -> int:
        val = raw_source.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        return default

    def _raw_float(key: str, default: float) -> float:
        val = raw_source.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        return default

    def _raw_bool(key: str, default: bool) -> bool:
        val = raw_source.get(key)
        return val if isinstance(val, bool) else default

    return {
        "enabled": enabled_val,
        "active": ws is not None,
        "provider": provider,
        "source": source,
        "model": model,
        "baseUrl": base_url,
        "fetchBaseUrl": fetch_base_url,
        "hasKey": bool(effective_key),
        "keyPreview": secret_preview(effective_key),
        "hasStoredKey": bool(stored_key),
        "storedKeyPreview": secret_preview(stored_key),
        "keySource": key_source,
        "maxResults": (
            ws.max_results
            if ws is not None
            else _raw_int("max_results", DEFAULT_WEB_SEARCH_MAX_RESULTS)
        ),
        "searchMaxQueries": (
            ws.search_max_queries
            if ws is not None
            else _raw_int("search_max_queries", DEFAULT_WEB_SEARCH_MAX_QUERIES)
        ),
        "timeoutSeconds": (
            ws.timeout_seconds
            if ws is not None
            else _raw_float("timeout_seconds", DEFAULT_WEB_SEARCH_TIMEOUT_SECONDS)
        ),
        "requestsPerSecond": (
            ws.requests_per_second
            if ws is not None
            else _raw_int("requests_per_second", DEFAULT_WEB_SEARCH_RPS)
        ),
        "fetch": ws.fetch if ws is not None else _raw_bool("fetch", True),
        "fetchMaxChars": (
            ws.fetch_max_chars
            if ws is not None
            else _raw_int("fetch_max_chars", DEFAULT_WEB_SEARCH_FETCH_MAX_CHARS)
        ),
        "digest": ws.digest if ws is not None else _raw_bool("digest", True),
        "digestThresholdChars": (
            ws.digest_threshold_chars
            if ws is not None
            else _raw_int("digest_threshold_chars", DEFAULT_WEB_SEARCH_DIGEST_THRESHOLD_CHARS)
        ),
        "maxInflightAsync": (
            ws.max_inflight_async
            if ws is not None
            else _raw_int("max_inflight_async", DEFAULT_WEB_SEARCH_MAX_INFLIGHT_ASYNC)
        ),
        "sendOriginalQuestion": (
            ws.send_original_question
            if ws is not None
            else _raw_bool("send_original_question", False)
        ),
        "lockedByConfigToml": locked,
        "configSource": config_source,
        "providers": list(WEB_SEARCH_PROVIDERS),
        "defaultModel": DEFAULT_WEB_SEARCH_MODEL,
    }


def _ws_editable_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    """抽取请求中显式提供的可编辑字段（规范化后），用于判断被锁定时是否真的改了值。"""
    fields: dict[str, Any] = {}

    def _add_str(camel: str, snake: str, *, lower: bool = False, strip_slash: bool = False) -> None:
        val = _ws_pick(raw, camel, snake)
        if val is _SENTINEL:
            return
        text = "" if val is None else str(val).strip()
        if lower:
            text = text.lower()
        if strip_slash:
            text = text.rstrip("/")
        fields[camel] = text

    def _add_num(camel: str, snake: str) -> None:
        val = _ws_pick(raw, camel, snake)
        if val is _SENTINEL:
            return
        if val is None or val == "":
            fields[camel] = None
            return
        try:
            fields[camel] = float(val)
        except (TypeError, ValueError):
            fields[camel] = val

    def _add_bool(camel: str, snake: str) -> None:
        val = _ws_pick(raw, camel, snake)
        if val is _SENTINEL:
            return
        fields[camel] = None if val is None else bool(val)

    _add_bool("enabled", "enabled")
    _add_str("provider", "provider", lower=True)
    _add_str("source", "source")
    _add_str("model", "model")
    _add_str("baseUrl", "base_url", strip_slash=True)
    _add_str("fetchBaseUrl", "fetch_base_url", strip_slash=True)
    _add_num("maxResults", "max_results")
    _add_num("searchMaxQueries", "search_max_queries")
    _add_num("timeoutSeconds", "timeout_seconds")
    _add_num("requestsPerSecond", "requests_per_second")
    _add_bool("fetch", "fetch")
    _add_num("fetchMaxChars", "fetch_max_chars")
    _add_bool("digest", "digest")
    _add_num("digestThresholdChars", "digest_threshold_chars")
    _add_num("maxInflightAsync", "max_inflight_async")
    _add_bool("sendOriginalQuestion", "send_original_question")
    return fields


def _validate_web_search_update(
    raw: Any,
    *,
    existing_store: Mapping[str, object],
    providers: Sequence[ProviderConfig],
    default_api_key: str,
    default_base_url: str,
    default_api: str = "openai-chat",
    env: Mapping[str, str],
    path: Path,
) -> tuple[dict[str, object], WebSearchConfig | None]:
    """纯内存校验界面提交的 web_search 配置，返回 (新 store 字典, 生效的 WebSearchConfig)。"""
    if not isinstance(raw, Mapping):
        raise ValueError("网页搜索设置必须是对象")

    store: dict[str, object] = dict(existing_store)

    raw_provider = _ws_pick(raw, "provider", "provider")
    raw_enabled = _ws_pick(raw, "enabled", "enabled")

    enabled: bool | None
    if raw_enabled is _SENTINEL:
        existing_enabled = store.get("enabled")
        enabled = existing_enabled if isinstance(existing_enabled, bool) else None
    elif raw_enabled is None or (isinstance(raw_enabled, str) and raw_enabled.strip() == "auto"):
        enabled = None
    else:
        enabled = _ws_bool(raw_enabled, "网页搜索 enabled ")

    provider_selected = ""
    if raw_provider is not _SENTINEL:
        if raw_provider is None:
            provider_selected = ""
        elif not isinstance(raw_provider, str):
            raise ValueError("网页搜索 provider 必须是字符串")
        else:
            provider_selected = raw_provider.strip().lower()
        if provider_selected == "":
            # 选择「不启用」等同显式关闭网页搜索
            enabled = False
        elif provider_selected not in WEB_SEARCH_PROVIDERS:
            choices = "、".join(WEB_SEARCH_PROVIDERS)
            raise ValueError(f"网页搜索提供方只能是 {choices}：{provider_selected!r}")
        else:
            store["provider"] = provider_selected
    provider_effective = str(store.get("provider") or DEFAULT_WEB_SEARCH_PROVIDER).strip().lower()
    if provider_effective not in WEB_SEARCH_PROVIDERS:
        choices = "、".join(WEB_SEARCH_PROVIDERS)
        raise ValueError(f"网页搜索提供方只能是 {choices}：{provider_effective!r}")
    store["provider"] = provider_effective

    if enabled is None:
        store.pop("enabled", None)
    else:
        store["enabled"] = enabled

    raw_source = _ws_pick(raw, "source", "source")
    if raw_source is not _SENTINEL:
        if raw_source is None or (isinstance(raw_source, str) and not raw_source.strip()):
            store.pop("source", None)
        elif not isinstance(raw_source, str):
            raise ValueError("网页搜索 source 必须是字符串")
        else:
            src = raw_source.strip()
            known_ids = {DEFAULT_PROVIDER_ID, *(item.id for item in providers)}
            if src not in known_ids:
                raise ValueError(f"网页搜索来源不存在：{src!r}")
            store["source"] = src

    raw_model = _ws_pick(raw, "model", "model")
    if raw_model is not _SENTINEL:
        if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
            store.pop("model", None)
        elif not isinstance(raw_model, str):
            raise ValueError("网页搜索模型必须是字符串")
        else:
            store["model"] = normalize_model_name(raw_model.strip(), "web_search.model")

    raw_base_url = _ws_pick(raw, "baseUrl", "base_url")
    if raw_base_url is not _SENTINEL:
        cleaned_url = _ws_url(raw_base_url, "网页搜索 Base URL ")
        if cleaned_url:
            store["base_url"] = cleaned_url
        else:
            store.pop("base_url", None)

    raw_fetch_base_url = _ws_pick(raw, "fetchBaseUrl", "fetch_base_url")
    if raw_fetch_base_url is not _SENTINEL:
        cleaned_fetch_url = _ws_url(raw_fetch_base_url, "网页抓取 Base URL ")
        if cleaned_fetch_url:
            store["fetch_base_url"] = cleaned_fetch_url
        else:
            store.pop("fetch_base_url", None)

    raw_api_key = _ws_pick(raw, "apiKey", "api_key")
    raw_clear = _ws_pick(raw, "clearApiKey", "clear_api_key")
    clear_key = False
    if raw_clear is not _SENTINEL and raw_clear is not None:
        clear_key = _ws_bool(raw_clear, "清空网页搜索 API key 标记")
    new_key = ""
    if raw_api_key is not _SENTINEL and raw_api_key is not None:
        if not isinstance(raw_api_key, str):
            raise ValueError("网页搜索 API key 必须是字符串")
        new_key = raw_api_key.strip()
    if clear_key and new_key:
        raise ValueError("不能同时填写新 API key 和清空已保存 API key")
    if clear_key:
        store.pop("api_key", None)
    elif new_key:
        store["api_key"] = new_key

    int_specs = (
        ("maxResults", "max_results", "网页搜索 max_results", 1, 50),
        ("searchMaxQueries", "search_max_queries", "网页搜索 search_max_queries", 1, 10),
        ("requestsPerSecond", "requests_per_second", "网页搜索 requests_per_second", 1, 50),
        ("fetchMaxChars", "fetch_max_chars", "网页抓取 fetch_max_chars", 1000, 1_000_000),
        (
            "digestThresholdChars",
            "digest_threshold_chars",
            "网页裁剪 digest_threshold_chars",
            500,
            50_000,
        ),
        (
            "maxInflightAsync",
            "max_inflight_async",
            "异步网页任务并发上限 max_inflight_async",
            1,
            10,
        ),
    )
    for camel, snake, label, low, high in int_specs:
        raw_num = _ws_pick(raw, camel, snake)
        if raw_num is _SENTINEL or raw_num is None or raw_num == "":
            continue
        store[snake] = _parse_int_range(
            raw_num,
            label=label,
            low=low,
            high=high,
            type_error=f"{label} 必须是整数",
            range_error=f"{label} 必须在 {low}-{high} 之间",
        )

    raw_timeout = _ws_pick(raw, "timeoutSeconds", "timeout_seconds")
    if raw_timeout is not _SENTINEL and raw_timeout is not None and raw_timeout != "":
        store["timeout_seconds"] = _ws_float_range(
            raw_timeout,
            label="网页搜索 timeout_seconds ",
            low=0,
            high=120,
        )

    bool_specs = (
        ("fetch", "fetch", "网页抓取开关 "),
        ("digest", "digest", "网页裁剪开关 "),
        ("sendOriginalQuestion", "send_original_question", "发送用户原始问题开关 "),
    )
    for camel, snake, label in bool_specs:
        raw_flag = _ws_pick(raw, camel, snake)
        if raw_flag is _SENTINEL or raw_flag is None:
            continue
        store[snake] = _ws_bool(raw_flag, label)

    try:
        if existing_store.get("api_key") and not new_key and not clear_key and enabled is not False:
            old_protocol = str(existing_store.get("provider") or DEFAULT_WEB_SEARCH_PROVIDER)
            old_base = normalize_web_search_base(
                old_protocol, str(existing_store.get("base_url") or "")
            )
            new_base = normalize_web_search_base(
                provider_effective, str(store.get("base_url") or "")
            )
            if (
                search_origin(old_base) != search_origin(new_base)
                or search_origin(str(existing_store.get("fetch_base_url") or old_base))
                != search_origin(str(store.get("fetch_base_url") or new_base))
                or (
                    old_protocol != provider_effective
                    and not {old_protocol, provider_effective} <= {"deepseek", "deepseek-official"}
                )
            ):
                raise ValueError("网页搜索协议或目标 origin 已变更，禁止沿用原密钥")
        effective = resolve_web_search_config(
            env=env,
            path=path,
            store_cfg=store,
            providers=providers,
            default_api_key=default_api_key,
            default_base_url=default_base_url,
            default_api=default_api,
        )
    except ConfigError as exc:
        raise ValueError(str(exc)) from exc
    return store, effective


def fresh_settings(base: Settings) -> tuple[Settings, Settings]:
    """Reload persistent configuration and UI overrides (caller holds settings lock)."""
    if config_path().exists():
        try:
            base = load_settings(require_model=False)
        except ConfigError as exc:
            raise ValueError("无法读取最新配置文件，请修正配置后重试") from exc
    current = persona.with_saved_identity(load_tui_settings(base))
    try:
        stored_search = load_web_search_store()
    except ConfigError:
        stored_search = {"enabled": False}
    if config_path().exists() or stored_search:
        try:
            ws = resolve_web_search_config(
                env=os.environ,
                path=config_path(),
                store_cfg=stored_search,
                providers=current.providers,
                default_api_key=current.api_key.get_secret_value(),
                default_base_url=current.base_url,
                default_api=current.api,
            )
        except ConfigError:
            ws = None
        current = current.model_copy(update={"web_search": ws})
    return base, current


def _search_sources_unchanged(raw: Any, existing: Mapping[str, Any]) -> bool:
    """Old clients may echo the read-only current list alongside the flat form."""
    if raw is _SENTINEL or raw is None:
        return True
    if not isinstance(raw, Mapping):
        return False
    current = redacted_search_sources_payload(existing)
    version = raw.get("schemaVersion", raw.get("schema_version", 2))
    if type(version) is not int or version != 2:
        return False
    if (
        type(raw.get("enabled")) is not bool
        or raw.get("enabled") != current["enabled"]
        or raw.get("defaultSourceId", raw.get("default_source_id")) != current["defaultSourceId"]
    ):
        return False
    rows = raw.get("sources")
    if not isinstance(rows, list) or len(rows) != len(current["sources"]):
        return False
    for incoming, old in zip(rows, current["sources"], strict=True):
        if not isinstance(incoming, Mapping) or incoming.get("id") != old["id"] or (
            incoming.get("protocol") != old["protocol"]
        ):
            return False
        if (
            incoming.get("apiKey")
            or incoming.get("api_key")
            or incoming.get("clearApiKey")
            or incoming.get("clear_api_key")
        ):
            return False
        # Do not confuse an omission of a hidden tuning field with changing its value.
        if any(
            key not in ("hasKey", "apiKeyPreview") and key in incoming and incoming[key] != val
            for key, val in old.items()
        ):
            return False
        # Newly supplied tuning fields not in old payload also constitute an edit.
        if set(incoming) - set(old) - {"apiKey", "clearApiKey"}:
            return False
    return True


def _prepare_settings_save(request: SettingsSaveRequest) -> Callable[[], SettingsSaveResult]:
    """Validate all fields in memory and return a write-only callback."""
    base = request.base
    current = request.current if request.current is not None else base

    # ---- 阶段 1：纯内存校验（零磁盘写入） --------------------------------------
    settings = edited_settings(
        current,
        current.model if request.model is None else request.model,
        current.base_url if request.base_url is None else request.base_url,
        (current.proxy or "") if request.proxy is None else request.proxy,
        (current.judge_model or "") if request.judge_model is None else request.judge_model,
    )
    api_key = SecretStr(request.api_key.strip()) if request.api_key.strip() else None
    api_key_name = request.api_key_name.strip()
    credentials = {
        "api_key": api_key or current.api_key,
        "api_key_name": api_key_name or current.api_key_name,
    }
    choices: dict[str, Any] = dict(credentials)

    if request.api is not _SENTINEL:
        if request.api not in API_KINDS:
            raise ValueError("默认来源的接口形式不合法")
        choices["api"] = request.api

    if request.reasoning_effort is not _SENTINEL:
        choices["reasoning_effort"] = normalize_reasoning_effort(request.reasoning_effort)

    if request.reasoning_off_value is not _SENTINEL:
        raw_off = request.reasoning_off_value
        choices["reasoning_off_value"] = (
            raw_off.strip() if isinstance(raw_off, str) and raw_off.strip() else None
        )

    if request.aux_models is not None:
        merged_aux, aux_updates = _parse_aux_models(current.aux_models, request.aux_models)
        if aux_updates:
            choices["aux_models"] = merged_aux
            if "judge" in aux_updates:
                choices["judge_model"] = aux_updates["judge"]
            if "instructions_clean" in aux_updates:
                choices["instructions_clean_model"] = aux_updates["instructions_clean"]

    if request.additional_dirs is not None:
        choices["additional_dirs"] = _parse_additional_dirs(request.additional_dirs)

    managed: tuple[ProviderConfig, ...] | None = None
    if request.providers is not _SENTINEL:
        existing = (
            request.provider_existing
            if request.provider_existing is not None
            else current.providers
        )
        managed = provider_service.parse_providers(request.providers, existing)

    user_name = normalize_display_name(
        current.user_name if request.user_name is None else request.user_name, "用户名称"
    )
    agent_name = normalize_display_name(
        current.agent_name if request.agent_name is None else request.agent_name, "助手名称"
    )
    choices["user_name"] = user_name
    choices["agent_name"] = agent_name

    if request.suggest_next is not None:
        choices["suggest_next"] = bool(request.suggest_next)
    if request.animate_status is not None:
        choices["animate_status"] = bool(request.animate_status)

    if request.suggest_count is not _SENTINEL:
        choices["suggest_count"] = _parse_int_range(
            request.suggest_count,
            label="下一问建议条数",
            low=SUGGEST_COUNT_MIN,
            high=SUGGEST_COUNT_MAX,
            type_error="下一问建议条数不合法",
            range_error=f"下一问建议条数必须在 {SUGGEST_COUNT_MIN}-{SUGGEST_COUNT_MAX} 之间",
        )

    if request.subagent_model is not _SENTINEL:
        raw_sm = str(request.subagent_model or "").strip()
        choices["subagent_model"] = (
            normalize_model_name(raw_sm, "subagent_model") if raw_sm else None
        )

    if request.subagent_reasoning_effort is not _SENTINEL:
        raw_se = str(request.subagent_reasoning_effort or "").strip().lower()
        choices["subagent_reasoning_effort"] = (
            None
            if raw_se in ("", "inherit", "auto", "default")
            else normalize_reasoning_effort(raw_se)
        )

    if request.worktree_post_apply_cmd is not _SENTINEL:
        raw_post = request.worktree_post_apply_cmd
        choices["worktree_post_apply_cmd"] = (
            raw_post.strip() if isinstance(raw_post, str) and raw_post.strip() else None
        )

    if request.model_context_profiles is not _SENTINEL:
        if request.model_context_profiles is None:
            # Explicit null resets the UI override to the current TOML base.
            # {} is a distinct explicit empty complete map.
            choices["model_context_profiles"] = dict(base.model_context_profiles)
        elif isinstance(request.model_context_profiles, Mapping):
            cleaned_profiles: dict[str, Any] = {}
            for raw_model, raw_prof in request.model_context_profiles.items():
                if not isinstance(raw_model, str):
                    raise ValueError("模型上下文画像的模型名非法")
                name = normalize_model_name(raw_model, "模型上下文画像路由")
                if name in cleaned_profiles:
                    raise ValueError("模型上下文画像路由重复")
                if not isinstance(raw_prof, Mapping):
                    raise ValueError(f"模型 {name} 的上下文画像必须为对象")
                entry = dict(raw_prof)
                # Retain old Web camel-case compatibility without accepting
                # conflicting aliases or dropping unknown/invalid fields.
                if "windowTokens" in entry:
                    if "window_tokens" in entry and entry["window_tokens"] != entry["windowTokens"]:
                        raise ValueError(f"模型 {name} 的窗口额度字段冲突")
                    entry["window_tokens"] = entry.pop("windowTokens")
                cleaned_profiles[name] = entry
            try:
                choices["model_context_profiles"] = parse_model_context_profiles(cleaned_profiles)
            except ConfigError as exc:
                raise ValueError(str(exc)) from exc
        else:
            raise ValueError("model_context_profiles 必须为对象或 null")

    if request.orchestration_preset is not _SENTINEL:
        raw_orch = request.orchestration_preset
        if isinstance(raw_orch, str):
            base_orch = current.orchestration
            try:
                parsed_mode = parse_orchestration(raw_orch).mode
            except ConfigError as exc:
                raise ValueError(str(exc)) from exc
            choices["orchestration"] = base_orch.model_copy(update={"mode": parsed_mode})
        elif isinstance(raw_orch, Mapping):
            try:
                choices["orchestration"] = parse_orchestration(raw_orch)
            except ConfigError as exc:
                raise ValueError(str(exc)) from exc
        elif isinstance(raw_orch, OrchestrationConfig):
            choices["orchestration"] = raw_orch
        else:
            raise ValueError("orchestration_preset 配置非法")

    if request.privacy_proxy is not _SENTINEL:
        raw_pp = request.privacy_proxy
        if isinstance(raw_pp, PrivacyProxySettings):
            choices["privacy_proxy"] = raw_pp
        elif isinstance(raw_pp, Mapping):
            try:
                merged_pp = {
                    **current.privacy_proxy.model_dump(mode="json"),
                    **dict(raw_pp),
                }
                choices["privacy_proxy"] = parse_privacy_proxy(merged_pp)
            except ConfigError as exc:
                raise ValueError(str(exc)) from exc
        else:
            raise ValueError("privacy_proxy 配置非法")

    if isinstance(request.policy_modes, Mapping):
        valid_policy_keys = (
            "branch_budget_mode",
            "file_hint_mode",
            "read_budget_mode",
            "request_guard_mode",
            "claim_gate_mode",
            "effort_policy_mode",
        )
        for pkey in valid_policy_keys:
            if pkey not in request.policy_modes:
                continue
            raw_mode = str(request.policy_modes[pkey] or "").strip().lower()
            if raw_mode not in ("off", "observe", "enforce"):
                raise ValueError(f"治理策略 {pkey} 仅支持 off / observe / enforce")
            choices[pkey] = raw_mode

    if request.subagent_timeout_seconds is not _SENTINEL:
        choices["subagent_timeout_seconds"] = _parse_int_range(
            request.subagent_timeout_seconds,
            label="子代理超时",
            low=1,
            high=3600,
            type_error="子代理超时必须是正整数（秒）",
            range_error="子代理超时必须在 1-3600 秒之间",
        )

    if request.max_subagent_depth is not _SENTINEL:
        choices["max_subagent_depth"] = _parse_int_range(
            request.max_subagent_depth,
            label="子代理最大深度",
            low=0,
            high=5,
            type_error="子代理最大深度必须是非负整数",
            range_error="子代理最大深度必须在 0-5 之间",
        )

    if request.max_active_subagents is not _SENTINEL:
        choices["max_active_subagents"] = _parse_int_range(
            request.max_active_subagents,
            label="子代理最大并发数",
            low=1,
            high=32,
            type_error="子代理最大并发数必须是正整数",
            range_error="子代理最大并发数必须在 1-32 之间",
        )

    if request.subagent_inherit_mcp is not None:
        choices["subagent_inherit_mcp"] = bool(request.subagent_inherit_mcp)

    validated_experts = _validate_experts(request.experts) if request.experts is not None else None
    validated_hooks = _validate_hooks(request.hooks) if request.hooks is not None else None
    validated_keys = _validate_keys(request.keys) if request.keys is not None else None
    validated_disabled_skills = (
        _validate_disabled_skills(request.disabled_skills)
        if request.disabled_skills is not None
        else None
    )

    if request.soul is not None and not isinstance(request.soul, str):
        raise ValueError("SOUL.md 内容必须是文本")
    if request.user_profile is not None and not isinstance(request.user_profile, str):
        raise ValueError("USER.md 内容必须是文本")

    eff_env = os.environ if request.env is None else request.env
    cfg_path = config_path() if request.config_file_path is None else request.config_file_path
    fixed_providers = tuple(p for p in current.providers if p.source == "config")
    effective_providers = (
        merge_providers(fixed_providers, managed) if managed is not None else current.providers
    )
    try:
        v2_search_on_disk = has_web_search_sources_store()
        existing_search_sources = load_web_search_sources_store()
        old_ws_store = load_web_search_store()
    except ConfigError as exc:
        raise ValueError(str(exc)) from exc
    search_sources_changed = not _search_sources_unchanged(
        request.search_sources, existing_search_sources
    )
    default_api = str(choices.get("api", settings.api))
    model_refs = (
        default_provider(settings.model_copy(update=credentials | {"api": default_api})),
        *effective_providers,
    )
    validated_ws_store: dict[str, object] | None = None
    recomputed_ws: WebSearchConfig | None = current.web_search
    ws_updated = False
    if request.web_search is not _SENTINEL and request.web_search is not None:
        if not isinstance(request.web_search, Mapping):
            raise ValueError("网页搜索设置必须是对象")
        if has_web_search_config_toml(cfg_path):
            current_payload = web_search_settings_payload(current, env=eff_env, path=cfg_path)
            raw_new_key = _ws_pick(request.web_search, "apiKey", "api_key")
            raw_clear_key = _ws_pick(request.web_search, "clearApiKey", "clear_api_key")
            wants_key_change = bool(
                (isinstance(raw_new_key, str) and raw_new_key.strip())
                or (raw_clear_key is not _SENTINEL and bool(raw_clear_key))
            )
            incoming_fields = _ws_editable_fields(request.web_search)
            current_fields = _ws_editable_fields(current_payload)
            changed = any(incoming_fields[k] != current_fields.get(k) for k in incoming_fields)
            if wants_key_change or changed:
                raise ValueError(
                    "网页搜索当前由 config.toml 的 [web_search] 只读接管，界面保存无法覆盖；"
                    "请直接编辑 config.toml"
                )
        else:
            current_payload = web_search_settings_payload(current, env=eff_env, path=cfg_path)
            raw_new_key = _ws_pick(request.web_search, "apiKey", "api_key")
            raw_clear_key = _ws_pick(request.web_search, "clearApiKey", "clear_api_key")
            wants_key_change = bool(
                (isinstance(raw_new_key, str) and raw_new_key.strip())
                or (raw_clear_key is not _SENTINEL and bool(raw_clear_key))
            )
            incoming_fields = _ws_editable_fields(request.web_search)
            current_fields = _ws_editable_fields(current_payload)
            ws_changed = wants_key_change or any(
                incoming_fields[k] != current_fields.get(k) for k in incoming_fields
            )
            if ws_changed:
                if v2_search_on_disk or search_sources_changed:
                    raise ValueError("网页搜索已迁移到多来源，请使用来源设置保存")
                validated_ws_store, recomputed_ws = _validate_web_search_update(
                    request.web_search,
                    existing_store=old_ws_store,
                    providers=effective_providers,
                    default_api_key=credentials["api_key"].get_secret_value(),
                    default_base_url=settings.base_url,
                    default_api=default_api,
                    env=eff_env,
                    path=cfg_path,
                )
                ws_updated = True
    if (
        not ws_updated
        and (
            managed is not None
            or api_key is not None
            or settings.base_url != current.base_url
            or default_api != current.api
        )
        and not search_sources_changed
    ):
        try:
            recomputed_ws = resolve_web_search_config(
                env=eff_env,
                path=cfg_path,
                store_cfg=old_ws_store,
                providers=effective_providers,
                default_api_key=credentials["api_key"].get_secret_value(),
                default_base_url=settings.base_url,
                default_api=default_api,
            )
        except ConfigError as exc:
            if v2_search_on_disk:
                raise ValueError(str(exc)) from exc
            # A legacy unavailable source may be disabled by an unrelated model update;
            # never retain the previous route or cached model credential.
            recomputed_ws = None
        ws_updated = True

    if ws_updated:
        choices["web_search"] = recomputed_ws

    settings = settings.model_copy(update=choices)

    validated_speech_sources: dict[str, Any] | None = None
    if request.speech_sources is not _SENTINEL and request.speech_sources is not None:
        validated_speech_sources = validate_speech_sources(
            request.speech_sources,
            load_speech_sources_store(),
        )

    validated_search_sources: dict[str, Any] | None = None
    if search_sources_changed:
        candidate_search_sources = validate_search_sources(
            request.search_sources,
            existing_search_sources,
            model_providers=model_refs,
            env=eff_env,
        )
        # Resolve the complete in-memory candidate BEFORE commit, including external overrides.
        try:
            recomputed_from_sources = resolve_web_search_config(
                env=eff_env,
                path=cfg_path,
                store_cfg=project_web_search_sources_store(candidate_search_sources),
                providers=effective_providers,
                default_api_key=credentials["api_key"].get_secret_value(),
                default_base_url=settings.base_url,
                default_api=default_api,
            )
        except ConfigError as exc:
            raise ValueError(str(exc)) from exc
        if candidate_search_sources != existing_search_sources or not v2_search_on_disk:
            validated_search_sources = candidate_search_sources
        settings = settings.model_copy(update={"web_search": recomputed_from_sources})
    else:
        check_model_provider_references(model_refs, existing_search_sources, env=eff_env)

    # ---- 阶段 2：在共享锁 + CAS 保护下校验世代并依次原子落盘 ---------------------
    def _commit_writes() -> SettingsSaveResult:
        nonlocal settings, managed
        if validated_keys is not None:
            save_keymap(validated_keys)
        if validated_experts is not None:
            feat.save_experts(validated_experts)
        if validated_hooks is not None:
            feat.save_hooks(validated_hooks)
        if validated_disabled_skills is not None:
            feat.save_disabled_skills(validated_disabled_skills)
        if validated_ws_store is not None:
            save_web_search_store(validated_ws_store)
        if validated_speech_sources is not None:
            save_speech_sources_store(validated_speech_sources)
        if validated_search_sources is not None:
            save_web_search_sources_store(validated_search_sources)

        updated_base = base.model_copy(update=credentials)
        eff_managed = managed
        if eff_managed is None and (api_key or api_key_name):
            eff_managed = tuple(p for p in current.providers if p.source == "ui")
        if eff_managed is not None:
            committed_base = provider_service.apply_providers(
                updated_base, eff_managed, api_key=api_key, api_key_name=api_key_name
            )
            committed_settings = settings.model_copy(update={"providers": committed_base.providers})
        else:
            committed_base = updated_base
            committed_settings = settings.model_copy(update={"providers": current.providers})

        save_settings(committed_base, committed_settings)

        changed_names = (user_name, agent_name) != (current.user_name, current.agent_name)
        if changed_names:
            persona.save_identity(user_name=user_name, agent_name=agent_name)

        if request.soul is not None:
            persona.write_text(persona.soul_path(), request.soul)
        if request.user_profile is not None:
            persona.write_text(persona.user_profile_path(), request.user_profile)
        if request.extra_write is not None:
            request.extra_write()
        return SettingsSaveResult(
            settings=committed_settings,
            base=committed_base,
            keys=load_keymap(),
            names_changed=changed_names,
            refresh_models=(
                committed_settings.base_url,
                committed_settings.api_key,
                committed_settings.providers,
            )
            != (current.base_url, current.api_key, current.providers),
        )

    return _commit_writes


def save_all_settings(request: SettingsSaveRequest) -> SettingsSaveResult:
    """Serialize actual validation, persistent writes and commit marker under one lock."""
    # Preserve pure/no-write preflight for callers of the original local API.
    if request.expected_revision is None:
        _prepare_settings_save(request)

    def prepare() -> Callable[[], SettingsSaveResult]:
        if not request.refresh_persisted:
            return _prepare_settings_save(request)
        base, current = fresh_settings(request.base)
        return _prepare_settings_save(
            replace(
                request,
                base=base,
                current=current,
                provider_existing=current.providers,
            )
        )

    def unreachable() -> SettingsSaveResult:
        raise AssertionError("settings prepare callback missing")

    written, outcome = run_settings_cas_transaction(
        unreachable,
        prepare_fn=prepare,
        expected_revision=request.expected_revision,
        operation_id=request.operation_id,
        request_payload=request.request_payload,
    )
    if written is not None:
        return replace(written, settings_revision=outcome.revision)
    # Deduplication never overwrites live Hub state with stale request values.
    (base, current, keys), _ = read_settings_snapshot(
        lambda: (*fresh_settings(request.base), load_keymap())
    )
    return SettingsSaveResult(
        settings=current,
        base=base,
        keys=keys,
        names_changed=False,
        refresh_models=False,
        settings_revision=outcome.revision,
        deduplicated=True,
    )


def _plugin_header_matches(line: str, name: str) -> bool:
    stripped = line.strip()
    return stripped in (f"[plugins.{name}]", f'[plugins."{name}"]')


def _set_section_key(lines: list[str], start: int, end: int, key: str, literal: str) -> int:
    """在 [start, end) 小节内设置 key = literal，返回新结束下标。"""
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for index in range(start + 1, end):
        if pattern.match(lines[index]):
            lines[index] = f"{key} = {literal}"
            return end
    lines.insert(end, f"{key} = {literal}")
    return end + 1


def set_plugin_enabled(
    name: str,
    enabled: bool,
    *,
    workspace: str | Path | None = None,
    path: Path | None = None,
) -> Path:
    target = config_path() if path is None else path
    result, _ = run_settings_cas_transaction(
        lambda: _set_plugin_enabled(name, enabled, workspace=workspace, path=target),
        config_dir=target.parent,
    )
    assert result is not None
    return result


def _set_plugin_enabled(
    name: str,
    enabled: bool,
    *,
    workspace: str | Path | None = None,
    path: Path | None = None,
) -> Path:
    """原子更新 config.toml 里 [plugins.<name>] 的 enabled（可选绑定项目工作区）。"""
    if not MCP_SERVER_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"插件名不合法：{name!r}")
    target = config_path() if path is None else path
    try:
        text = target.read_text(encoding="utf-8") if target.exists() else ""
    except OSError as exc:
        raise ValueError(f"无法读取配置文件 {target}：{exc}") from exc
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if _plugin_header_matches(line, name)), None)
    literal = "true" if enabled else "false"
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend([f"[plugins.{name}]", f"enabled = {literal}"])
        end = len(lines)
    else:
        end = len(lines)
        for i in range(start + 1, len(lines)):
            stripped = lines[i].strip()
            if stripped.startswith("[") and not stripped.startswith("#"):
                end = i
                break
        end = _set_section_key(lines, start, end, "enabled", literal)
    if enabled and workspace is not None:
        if start is None:
            lines.append(f"project_workspace = {json_literal(normalize_workspace(workspace))}")
        else:
            end = _set_section_key(
                lines, start, end, "project_workspace", json_literal(normalize_workspace(workspace))
            )
    content = "\n".join(lines).rstrip("\n") + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=target.parent, mode="w", encoding="utf-8", delete=False
    ) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    os.replace(temp, target)
    return target


def json_literal(value: str) -> str:
    """把字符串写成 TOML/JSON 兼容的双引号字面量（转义反斜杠与引号）。"""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
