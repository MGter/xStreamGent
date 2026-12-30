"""语音与搜索多来源管理、校验、脱敏回显与服务端探测（0045）。

分层约束：本模块属于 L3（``xsgent.app``），复用 L0 配置、L1 搜索协议及网络库，
严禁导入 ``xsgent.web``。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from xsgent.app.speech_transport import (
    DEEPSEEK_ASR_DEFAULT_MODEL,
    DEEPSEEK_ASR_MAX_DURATION_SECONDS,
    DEEPSEEK_ASR_OFFICIAL_HOST,
    DEEPSEEK_ASR_URL,
    DOUBAO_DEFAULT_MODEL,
    DOUBAO_DEFAULT_TIER,
    DOUBAO_DELAY_BY_TIER,
    DOUBAO_REALTIME_OFFICIAL_HOST,
    DOUBAO_REALTIME_WSS_URL,
    SPEECH_UPSTREAM_SLOTS,
    SpeechProtocolError,
    connect_speech_upstream,
    connection_error_kind,
    decode_speech_event,
    deepseek_asr_endpoint,
    encode_pcm16_wav,
    speech_audio_event,
    speech_close_event,
    speech_create_event,
    speech_endpoint,
    speech_key,
    transcribe_deepseek_asr,
)
from xsgent.config import (
    DEFAULT_WEB_SEARCH_MODEL,
    MAX_SEARCH_SOURCES,
    MAX_SEARCH_STORE_BYTES,
    MAX_SPEECH_SOURCES,
    MAX_SPEECH_SOURCES_STORE_BYTES,
    SEARCH_SOURCE_TUNING_KEYS,
    ConfigError,
    ProviderConfig,
    has_web_search_config_toml,
    normalize_web_search_base,
    resolve_search_provider_reference,
    resolve_search_source_config,
    search_origin,
    secret_preview,
    web_search_default_base,
)

SPEECH_SOURCES_SCHEMA_VERSION = 1
SEARCH_SOURCES_SCHEMA_VERSION = 2

DOUBAO_REALTIME_PROTOCOL = "doubao-asr-realtime"
DEEPSEEK_ASR_PROTOCOL = "deepseek-asr"
DOUBAO_VALID_TIERS: frozenset[str] = frozenset(DOUBAO_DELAY_BY_TIER)

SPEECH_PROTOCOLS: frozenset[str] = frozenset(
    {DOUBAO_REALTIME_PROTOCOL, DEEPSEEK_ASR_PROTOCOL}
)
SEARCH_PROTOCOLS: frozenset[str] = frozenset(
    {"deepseek", "deepseek-official", "tavily", "brave", "serper", "searxng"}
)

_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TEST_TIMEOUT_SECONDS = 12.0
_MAX_TEST_RESPONSE_BYTES = 256 * 1024
_DEFAULT_TEST_QUERY = "Python"

_SEARCH_PROTOCOL_DEFAULT_ENDPOINTS = {
    protocol: web_search_default_base(protocol) for protocol in SEARCH_PROTOCOLS
}
_SEARCH_TUNING_CAMEL = {
    "max_tokens": "maxTokens",
    "max_uses": "maxUses",
    "max_results": "maxResults",
    "search_max_queries": "searchMaxQueries",
    "timeout_seconds": "timeoutSeconds",
    "requests_per_second": "requestsPerSecond",
    "send_original_question": "sendOriginalQuestion",
    "fetch": "fetch",
    "fetch_base_url": "fetchBaseUrl",
    "fetch_max_chars": "fetchMaxChars",
    "digest": "digest",
    "digest_threshold_chars": "digestThresholdChars",
    "max_inflight_async": "maxInflightAsync",
}
_SEARCH_TUNING_LIMITS = {
    "max_tokens": (1, 32768),
    "max_uses": (1, 20),
    "max_results": (1, 50),
    "search_max_queries": (1, 10),
    "requests_per_second": (1, 50),
    "fetch_max_chars": (1000, 1_000_000),
    "digest_threshold_chars": (500, 50_000),
    "max_inflight_async": (1, 10),
}


@dataclass(frozen=True)
class SourceTestResult:
    """服务端草稿测试结果（不落盘、不修改默认项）。"""

    ok: bool
    kind: str
    mode: str
    target_host: str
    billed: bool
    message: str
    error_kind: str = ""
    query: str = ""
    title: str = ""
    domain: str = ""
    empty_result: bool = False

    def payload(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "kind": self.kind,
            "mode": self.mode,
            "targetHost": self.target_host,
            "billed": self.billed,
            "message": self.message,
            "errorKind": self.error_kind,
            "query": self.query,
            "title": self.title,
            "domain": self.domain,
            "emptyResult": self.empty_result,
        }


def speech_presets() -> list[dict[str, Any]]:
    """内置语音来源公司与协议预设。"""
    return [
        {
            "id": "volcengine-doubao-realtime",
            "company": "火山引擎",
            "label": "豆包语音 · 实时识别",
            "protocol": DOUBAO_REALTIME_PROTOCOL,
            "endpoint": DOUBAO_REALTIME_WSS_URL,
            "lockedHost": DOUBAO_REALTIME_OFFICIAL_HOST,
            "model": DOUBAO_DEFAULT_MODEL,
            "tier": DOUBAO_DEFAULT_TIER,
            "autoPunctuate": True,
            "tierSupported": False,
            "autoPunctuateSupported": False,
            "requiresKey": True,
            "streaming": True,
        },
        {
            "id": "deepseek-asr",
            "company": "DeepSeek",
            "label": "DeepSeek · 语音转文字（文件上传）",
            "protocol": DEEPSEEK_ASR_PROTOCOL,
            "endpoint": DEEPSEEK_ASR_URL,
            "lockedHost": DEEPSEEK_ASR_OFFICIAL_HOST,
            "model": DEEPSEEK_ASR_DEFAULT_MODEL,
            "tier": DOUBAO_DEFAULT_TIER,
            "autoPunctuate": True,
            "tierSupported": False,
            "autoPunctuateSupported": False,
            "requiresKey": True,
            "streaming": False,
            "maxDurationSeconds": int(DEEPSEEK_ASR_MAX_DURATION_SECONDS),
        },
    ]


def search_presets() -> list[dict[str, Any]]:
    """内置搜索来源公司与协议预设。"""
    return [
        {
            "id": "deepseek-search",
            "company": "DeepSeek",
            "label": "DeepSeek 原生搜索",
            "protocol": "deepseek",
            "endpoint": _SEARCH_PROTOCOL_DEFAULT_ENDPOINTS["deepseek"],
            "model": DEFAULT_WEB_SEARCH_MODEL,
            "supportsProviderRef": True,
            "requiresKey": True,
        },
        {
            "id": "deepseek-official-search",
            "company": "DeepSeek",
            "label": "DeepSeek 官方直连",
            "protocol": "deepseek-official",
            "endpoint": _SEARCH_PROTOCOL_DEFAULT_ENDPOINTS["deepseek-official"],
            "model": DEFAULT_WEB_SEARCH_MODEL,
            "supportsProviderRef": True,
            "requiresKey": True,
        },
        {
            "id": "tavily-search",
            "company": "Tavily",
            "label": "Tavily Search API",
            "protocol": "tavily",
            "endpoint": _SEARCH_PROTOCOL_DEFAULT_ENDPOINTS["tavily"],
            "supportsProviderRef": False,
            "requiresKey": True,
        },
        {
            "id": "brave-search",
            "company": "Brave",
            "label": "Brave Search API",
            "protocol": "brave",
            "endpoint": _SEARCH_PROTOCOL_DEFAULT_ENDPOINTS["brave"],
            "supportsProviderRef": False,
            "requiresKey": True,
        },
        {
            "id": "serper-search",
            "company": "Serper",
            "label": "Serper Google Search",
            "protocol": "serper",
            "endpoint": _SEARCH_PROTOCOL_DEFAULT_ENDPOINTS["serper"],
            "supportsProviderRef": False,
            "requiresKey": True,
        },
        {
            "id": "searxng-search",
            "company": "自托管 / SearXNG",
            "label": "SearXNG 实例",
            "protocol": "searxng",
            "endpoint": "",
            "supportsProviderRef": False,
            "requiresKey": False,
        },
    ]


def _pick(mapping: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _normalize_endpoint(raw: str, *, protocol: str, kind: str) -> tuple[str, str]:
    """按协议校验地址合法性，返回 ``(normalized_url, host)``。"""
    url = raw.strip()
    if kind == "speech" and protocol == DOUBAO_REALTIME_PROTOCOL:
        return speech_endpoint(raw), DOUBAO_REALTIME_OFFICIAL_HOST
    if kind == "speech" and protocol == DEEPSEEK_ASR_PROTOCOL:
        return deepseek_asr_endpoint(raw), DEEPSEEK_ASR_OFFICIAL_HOST

    try:
        url = normalize_web_search_base(protocol, url)
        return url, search_origin(url)[1]
    except ConfigError as exc:
        raise ValueError(str(exc)) from exc


def _resolve_secret(
    *,
    incoming_key: str,
    clear_key: bool,
    existing: Mapping[str, Any] | None,
    new_protocol: str,
    new_host: str,
    label: str,
) -> str:
    """保留或替换密钥；主机或协议变更后禁止沿用旧密钥。"""
    cleaned = incoming_key.strip()
    if clear_key:
        return ""
    if cleaned:
        return cleaned
    if existing is None:
        return ""
    existing_key = str(existing.get("api_key") or "").strip()
    if not existing_key:
        return ""
    old_protocol = str(existing.get("protocol") or "").strip()
    old_endpoint = str(existing.get("endpoint") or "").strip()
    old_host = (urlsplit(old_endpoint).hostname or "").lower() if old_endpoint else ""
    if old_protocol != new_protocol or old_host != new_host:
        raise ValueError(
            f"{label} 的协议或目标主机已变更，禁止沿用原密钥，请重新填写密钥或显式清除"
        )
    return existing_key


def _speech_text(
    row: Mapping[str, Any], *keys: str, default: str = "", max_bytes: int = 128,
) -> str:
    value = _pick(row, *keys, default=default)
    if not isinstance(value, str):
        raise ValueError("语音来源字段格式不合法")
    try:
        if len(value.encode("utf-8")) > max_bytes or any(ord(c) < 32 for c in value):
            raise ValueError("语音来源字段超出上限或含控制字符")
    except UnicodeError as exc:
        raise ValueError("语音来源字段编码不合法") from exc
    return value.strip()


def _speech_bool(row: Mapping[str, Any], *keys: str, default: bool) -> bool:
    value = _pick(row, *keys, default=default)
    if not isinstance(value, bool):
        raise ValueError("语音来源布尔字段格式不合法")
    return value


def _speech_official_endpoint(protocol: str) -> tuple[str, str]:
    if protocol == DOUBAO_REALTIME_PROTOCOL:
        return DOUBAO_REALTIME_WSS_URL, DOUBAO_REALTIME_OFFICIAL_HOST
    if protocol == DEEPSEEK_ASR_PROTOCOL:
        return DEEPSEEK_ASR_URL, DEEPSEEK_ASR_OFFICIAL_HOST
    raise ValueError("不支持的语音协议")


def _speech_secret(
    incoming: str,
    clear: bool,
    existing: Mapping[str, Any] | None,
    *,
    protocol: str = DOUBAO_REALTIME_PROTOCOL,
    endpoint: str = DOUBAO_REALTIME_WSS_URL,
) -> str:
    if clear:
        return ""
    if incoming:
        return speech_key(incoming)
    if existing is None:
        return ""
    expected_endpoint, _ = _speech_official_endpoint(protocol)
    # A hand-edited, cross-protocol or invalid endpoint must not donate its saved key.
    if existing.get("protocol") != protocol:
        raise ValueError("语音来源协议已变更或不合法，禁止沿用旧密钥")
    if existing.get("endpoint") != expected_endpoint or endpoint != expected_endpoint:
        raise ValueError("语音来源地址不合法，禁止沿用旧密钥")
    return speech_key(existing.get("api_key", ""))


def validate_speech_sources(
    raw: Any,
    existing_store: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a complete draft before saving, including bounds and key preservation."""
    if not isinstance(raw, Mapping):
        raise ValueError("语音来源配置必须是对象")
    version = _pick(raw, "schemaVersion", "schema_version", default=SPEECH_SOURCES_SCHEMA_VERSION)
    if type(version) is not int or version != SPEECH_SOURCES_SCHEMA_VERSION:
        raise ValueError("语音来源配置版本不支持")
    existing_map: dict[str, Mapping[str, Any]] = {}
    if existing_store is not None:
        if not isinstance(existing_store, Mapping) or (
            existing_store.get("schema_version") != SPEECH_SOURCES_SCHEMA_VERSION
        ):
            raise ValueError("已保存语音来源版本不支持")
        # Verify the complete old configuration before any overwrite.
        existing = _validate_stored_speech_sources(existing_store)
        existing_map = {item["id"]: item for item in existing["sources"]}

    enabled = _speech_bool(raw, "enabled", default=False)
    default_id = _speech_text(raw, "defaultSourceId", "default_source_id", max_bytes=64)
    raw_sources = _pick(raw, "sources", default=[])
    if not isinstance(raw_sources, list) or len(raw_sources) > MAX_SPEECH_SOURCES:
        raise ValueError("语音来源列表不合法或超出上限")

    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for entry in raw_sources:
        if not isinstance(entry, Mapping):
            raise ValueError("语音来源必须是对象")
        source_id = _speech_text(entry, "id", max_bytes=64)
        if not _SOURCE_ID_RE.fullmatch(source_id) or source_id in seen_ids:
            raise ValueError("语音来源 ID 不合法或重复")
        seen_ids.add(source_id)
        name = _speech_text(entry, "name")
        if not name:
            raise ValueError("语音来源缺少昵称")
        company = _speech_text(entry, "company", default="自定义") or "自定义"
        protocol = _speech_text(entry, "protocol", default=DOUBAO_REALTIME_PROTOCOL)
        if protocol not in SPEECH_PROTOCOLS:
            raise ValueError("不支持的语音协议")
        raw_endpoint = _speech_text(entry, "endpoint", max_bytes=512)
        if protocol == DEEPSEEK_ASR_PROTOCOL:
            endpoint = deepseek_asr_endpoint(raw_endpoint)
            model = (
                _speech_text(entry, "model", default=DEEPSEEK_ASR_DEFAULT_MODEL)
                or DEEPSEEK_ASR_DEFAULT_MODEL
            )
            if model != DEEPSEEK_ASR_DEFAULT_MODEL:
                raise ValueError("不支持的 DeepSeek 语音模型")
            tier = _speech_text(entry, "tier", default=DOUBAO_DEFAULT_TIER) or DOUBAO_DEFAULT_TIER
            if tier not in DOUBAO_VALID_TIERS:
                raise ValueError("不支持的识别档位")
        else:
            endpoint = speech_endpoint(raw_endpoint)
            model = (
                _speech_text(entry, "model", default=DOUBAO_DEFAULT_MODEL)
                or DOUBAO_DEFAULT_MODEL
            )
            tier = _speech_text(entry, "tier", default=DOUBAO_DEFAULT_TIER)
            if model != DOUBAO_DEFAULT_MODEL:
                raise ValueError("不支持的豆包实时语音模型")
            if tier not in DOUBAO_VALID_TIERS:
                raise ValueError("不支持的识别档位")
        auto_punctuate = _speech_bool(entry, "autoPunctuate", "auto_punctuate", default=True)
        item_enabled = _speech_bool(entry, "enabled", default=True)
        api_key_name = _speech_text(entry, "apiKeyName", "api_key_name", max_bytes=256)
        incoming_key = _speech_text(entry, "apiKey", "api_key", max_bytes=4096)
        clear_key = _speech_bool(entry, "clearApiKey", "clear_api_key", default=False)
        secret = _speech_secret(
            incoming_key,
            clear_key,
            existing_map.get(source_id),
            protocol=protocol,
            endpoint=endpoint,
        )
        normalized.append(
            {
                "id": source_id, "name": name, "company": company, "protocol": protocol,
                "endpoint": endpoint, "model": model, "tier": tier,
                "auto_punctuate": auto_punctuate, "enabled": item_enabled,
                "api_key_name": api_key_name, "api_key": secret,
            }
        )

    if default_id:
        match = next((s for s in normalized if s["id"] == default_id), None)
        if match is None:
            raise ValueError("默认语音来源不存在")
        if enabled and not match["enabled"]:
            raise ValueError("默认语音来源已停用，请先启用或更换默认项")
        if enabled and not match["api_key"]:
            raise ValueError("默认语音来源缺少 API Key")
    elif enabled:
        raise ValueError("启用语音听写前必须选择一个默认语音来源")
    result = {
        "schema_version": SPEECH_SOURCES_SCHEMA_VERSION,
        "enabled": enabled,
        "default_source_id": default_id,
        "sources": normalized,
    }
    if len(json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8")) > (
        MAX_SPEECH_SOURCES_STORE_BYTES
    ):
        raise ValueError("语音来源配置超出上限")
    return result


def _validate_stored_speech_sources(store: Mapping[str, Any]) -> dict[str, Any]:
    if (
        type(store.get("schema_version")) is not int
        or store.get("schema_version") != SPEECH_SOURCES_SCHEMA_VERSION
        or not isinstance(store.get("sources"), list)
    ):
        raise ValueError("已保存语音来源版本或结构不支持")
    for row in store["sources"]:
        if not isinstance(row, Mapping):
            raise ValueError("已保存语音来源端点或协议不合法")
        protocol = row.get("protocol")
        if not isinstance(protocol, str) or protocol not in SPEECH_PROTOCOLS:
            raise ValueError("已保存语音来源端点或协议不合法")
        expected_endpoint, _ = _speech_official_endpoint(protocol)
        if row.get("endpoint") != expected_endpoint:
            raise ValueError("已保存语音来源端点或协议不合法")
    return validate_speech_sources(store)


def _search_text(value: Any, *, limit: int = 4096) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("搜索来源文本字段格式或长度非法")
    return value.strip()


def _search_flag(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} 必须为布尔值")
    return value


def _search_tuning(entry: Mapping[str, Any], old: Mapping[str, Any] | None) -> dict[str, Any]:
    tuning: dict[str, Any] = {}
    for key in sorted(SEARCH_SOURCE_TUNING_KEYS):
        camel = _SEARCH_TUNING_CAMEL[key]
        value = _pick(entry, camel, key, default=(old or {}).get(key))
        if value is None:
            continue
        if key in _SEARCH_TUNING_LIMITS:
            lo, hi = _SEARCH_TUNING_LIMITS[key]
            if type(value) is not int or not lo <= value <= hi:
                raise ValueError(f"搜索来源 {key} 超出范围")
        elif key == "timeout_seconds":
            if type(value) not in (int, float) or not 0 < value <= 120:
                raise ValueError("搜索来源 timeout_seconds 超出范围")
        elif key == "fetch_base_url":
            value = _search_text(value, limit=2048)
            if value:
                try:
                    search_origin(value)
                except ConfigError as exc:
                    raise ValueError(str(exc)) from exc
        else:
            value = _search_flag(value, key)
        tuning[key] = value
    return tuning


def _build_search_source(
    entry: Mapping[str, Any],
    old: Mapping[str, Any] | None,
    model_providers: Sequence[ProviderConfig],
    env: Mapping[str, str],
    *,
    require_key: bool = False,
    probe: bool = False,
) -> dict[str, Any]:
    """Normalize one source; reference and independent credentials cannot be combined."""
    source_id = _search_text(entry.get("id"), limit=64)
    protocol = _search_text(entry.get("protocol"), limit=40).lower()
    if protocol not in SEARCH_PROTOCOLS:
        raise ValueError("不支持的搜索协议")
    name = _search_text(entry.get("name"), limit=128)
    if not probe and (not _SOURCE_ID_RE.fullmatch(source_id) or not name):
        raise ValueError("搜索来源 ID 或昵称非法")
    company = _search_text(entry.get("company"), limit=128) or "自定义"
    endpoint_raw = _search_text(entry.get("endpoint"), limit=2048)
    provider_ref = _search_text(_pick(entry, "providerRef", "provider_ref"), limit=64)
    item_enabled = _search_flag(_pick(entry, "enabled", default=True), "搜索来源 enabled")
    api_key_name = _search_text(_pick(entry, "apiKeyName", "api_key_name"), limit=128)
    incoming_key = _search_text(_pick(entry, "apiKey", "api_key"), limit=4096)
    clear_key = _search_flag(
        _pick(entry, "clearApiKey", "clear_api_key", default=False), "clearApiKey"
    )
    if incoming_key and clear_key:
        raise ValueError("不能同时填写新 API Key 和清空密钥")
    model = _search_text(entry.get("model"), limit=256)
    tuning = _search_tuning(entry, old)
    try:
        if provider_ref:
            if incoming_key:
                raise ValueError("搜索来源不能同时填写 API Key 和引用模型来源")
            endpoint, _ = resolve_search_provider_reference(
                protocol,
                provider_ref,
                endpoint_raw,
                model_providers,
                env,
                fetch_base_url=str(tuning.get("fetch_base_url") or ""),
                require_key=require_key,
            )
            # Persist the reference, never the borrowed secret. Switching to ref discards own key.
            secret = ""
        else:
            endpoint = normalize_web_search_base(protocol, endpoint_raw)
            secret = "" if clear_key else incoming_key
            if protocol == "searxng" and secret:
                raise ValueError("当前 SearXNG 搜索协议不发送认证密钥")
            if not clear_key and not incoming_key and old is not None:
                old_key = _search_text(old.get("api_key"), limit=4096)
                if old_key:
                    old_protocol = _search_text(old.get("protocol"), limit=40)
                    old_base = normalize_web_search_base(
                        old_protocol, _search_text(old.get("endpoint"), limit=2048)
                    )
                    old_fetch = _search_text(old.get("fetch_base_url"), limit=2048)
                    new_fetch = str(tuning.get("fetch_base_url") or "")
                    if (
                        old.get("provider_ref")
                        or old_protocol != protocol
                        or search_origin(old_base) != search_origin(endpoint)
                        or search_origin(old_fetch or old_base)
                        != search_origin(new_fetch or endpoint)
                    ):
                        raise ValueError("搜索来源协议或目标 origin 已变更，禁止沿用原密钥")
                    secret = old_key
            if require_key and protocol != "searxng" and not secret:
                raise ValueError("该搜索协议需要 API Key")
    except ConfigError as exc:
        raise ValueError(str(exc)) from exc
    if protocol == "searxng" and secret:
        raise ValueError("当前 SearXNG 搜索协议不发送认证密钥")
    if secret:
        try:
            secure = search_origin(endpoint)[0] == "https" and (
                not tuning.get("fetch_base_url")
                or search_origin(str(tuning["fetch_base_url"]))[0] == "https"
            )
        except ConfigError as exc:
            raise ValueError(str(exc)) from exc
        if not secure:
            raise ValueError("含凭据的多来源搜索及抓取端点必须使用 HTTPS")
    return {
        "id": source_id,
        "name": name,
        "company": company,
        "protocol": protocol,
        "endpoint": endpoint,
        "model": model,
        "provider_ref": provider_ref,
        "enabled": item_enabled,
        "api_key_name": api_key_name,
        "api_key": secret,
        **tuning,
    }


def validate_search_sources(
    raw: Any,
    existing_store: Mapping[str, Any] | None = None,
    *,
    model_providers: Sequence[ProviderConfig] = (),
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Pure source-list validation. Resolve active candidate before a settings transaction."""
    if not isinstance(raw, Mapping):
        raise ValueError("搜索来源配置必须是对象")
    version = _pick(raw, "schemaVersion", "schema_version", default=2)
    if type(version) is not int or version != SEARCH_SOURCES_SCHEMA_VERSION:
        raise ValueError("不支持的搜索来源配置版本")
    if existing_store is not None and existing_store.get("schema_version", 2) != 2:
        raise ValueError("未知旧搜索来源配置版本，拒绝覆盖")
    existing_map = {
        str(item["id"]): item
        for item in (existing_store or {}).get("sources") or ()
        if isinstance(item, Mapping) and isinstance(item.get("id"), str)
    }
    enabled = _search_flag(_pick(raw, "enabled", default=False), "搜索来源 enabled")
    default_id = _search_text(_pick(raw, "defaultSourceId", "default_source_id"), limit=64)
    raw_sources = _pick(raw, "sources", default=[])
    if not isinstance(raw_sources, list) or len(raw_sources) > MAX_SEARCH_SOURCES:
        raise ValueError("搜索来源列表格式或数量非法")
    eff_env = os.environ if env is None else env
    seen_ids: set[str] = set()
    normalized = []
    for entry in raw_sources:
        if not isinstance(entry, Mapping):
            raise ValueError("搜索来源必须是对象")
        sid = _search_text(entry.get("id"), limit=64)
        if sid in seen_ids:
            raise ValueError("搜索来源 ID 重复")
        seen_ids.add(sid)
        row = _build_search_source(
            entry,
            existing_map.get(sid),
            model_providers,
            eff_env,
            require_key=enabled and sid == default_id,
        )
        normalized.append(row)
    selected = next((row for row in normalized if row["id"] == default_id), None)
    if default_id and selected is None:
        raise ValueError("默认搜索来源不存在")
    if enabled:
        if selected is None or not selected["enabled"]:
            raise ValueError("启用网页搜索前必须选择有效的已启用默认搜索来源")
        try:
            resolve_search_source_config(selected, model_providers, eff_env)
        except ConfigError as exc:
            raise ValueError(str(exc)) from exc
    payload = {
        "schema_version": SEARCH_SOURCES_SCHEMA_VERSION,
        "enabled": enabled,
        "default_source_id": default_id,
        "sources": normalized,
    }

    if (
        len(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf8"))
        > MAX_SEARCH_STORE_BYTES
    ):
        raise ValueError("网页搜索配置超过大小上限")
    return payload


def check_model_provider_references(
    new_providers: Sequence[ProviderConfig],
    search_sources_store: Mapping[str, Any] | None,
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """Block provider deletions/endpoint, scheme or protocol changes before writes."""
    if not isinstance(search_sources_store, Mapping):
        return
    active = search_sources_store.get("enabled") is True
    default_id = search_sources_store.get("default_source_id")
    for row in search_sources_store.get("sources") or ():
        if not isinstance(row, Mapping) or not row.get("provider_ref"):
            continue
        try:
            resolve_search_provider_reference(
                str(row.get("protocol") or ""),
                str(row["provider_ref"]),
                str(row.get("endpoint") or ""),
                new_providers,
                os.environ if env is None else env,
                fetch_base_url=str(row.get("fetch_base_url") or ""),
                require_key=bool(active and row.get("id") == default_id),
            )
        except ConfigError as exc:
            raise ValueError(
                "模型来源正被默认搜索来源或其他搜索来源引用，请先修正或解绑：" + str(exc)
            ) from exc


def redacted_speech_sources_payload(store: Mapping[str, Any] | None) -> dict[str, Any]:
    """返回脱敏后的语音来源前端展示结构（绝不回传原始密钥）。"""
    data = _validate_stored_speech_sources(store) if isinstance(store, Mapping) else {}
    rows: list[dict[str, Any]] = []
    for item in data.get("sources") or ():
        if not isinstance(item, Mapping):
            continue
        secret = str(item.get("api_key") or "").strip()
        protocol = str(item.get("protocol") or DOUBAO_REALTIME_PROTOCOL)
        default_endpoint = (
            DEEPSEEK_ASR_URL if protocol == DEEPSEEK_ASR_PROTOCOL else DOUBAO_REALTIME_WSS_URL
        )
        default_model = (
            DEEPSEEK_ASR_DEFAULT_MODEL
            if protocol == DEEPSEEK_ASR_PROTOCOL
            else DOUBAO_DEFAULT_MODEL
        )
        rows.append(
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "company": str(item.get("company") or ""),
                "protocol": protocol,
                "endpoint": str(item.get("endpoint") or default_endpoint),
                "model": str(item.get("model") or default_model),
                "tier": str(item.get("tier") or DOUBAO_DEFAULT_TIER),
                "autoPunctuate": bool(item.get("auto_punctuate", True)),
                "enabled": bool(item.get("enabled", True)),
                "apiKeyName": str(item.get("api_key_name") or ""),
                "hasKey": bool(secret),
                "apiKeyPreview": secret_preview(secret) if secret else "",
            }
        )
    return {
        "schemaVersion": SPEECH_SOURCES_SCHEMA_VERSION,
        "enabled": bool(data.get("enabled", False)),
        "defaultSourceId": str(data.get("default_source_id") or ""),
        "sources": rows,
    }


def redacted_search_sources_payload(
    store: Mapping[str, Any] | None,
    *,
    env: Mapping[str, str] | None = None,
    cfg_path: Path | None = None,
) -> dict[str, Any]:
    """返回脱敏后的搜索来源前端展示结构，并标注外部覆盖来源。"""
    data = store if isinstance(store, Mapping) else {}
    override_source = ""
    eff_env = os.environ if env is None else env
    if any(
        (k.startswith("XSGENT_WEB_SEARCH_") or k == "DEEPSEEK_SEARCH_BASE_URL")
        and eff_env.get(k, "").strip()
        for k in eff_env
    ):
        override_source = "env"
    if not override_source and has_web_search_config_toml(cfg_path):
        override_source = "config.toml"

    rows: list[dict[str, Any]] = []
    for item in data.get("sources") or ():
        if not isinstance(item, Mapping):
            continue
        secret = str(item.get("api_key") or "").strip()
        rows.append(
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "company": str(item.get("company") or ""),
                "protocol": str(item.get("protocol") or ""),
                "endpoint": str(item.get("endpoint") or ""),
                "model": str(item.get("model") or ""),
                "providerRef": str(item.get("provider_ref") or ""),
                "enabled": bool(item.get("enabled", True)),
                "apiKeyName": str(item.get("api_key_name") or ""),
                "hasKey": bool(secret),
                "apiKeyPreview": secret_preview(secret) if secret else "",
                **{camel: item[key] for key, camel in _SEARCH_TUNING_CAMEL.items() if key in item},
            }
        )
    return {
        "schemaVersion": SEARCH_SOURCES_SCHEMA_VERSION,
        "enabled": bool(data.get("enabled", False)),
        "defaultSourceId": str(data.get("default_source_id") or ""),
        "overrideSource": override_source,
        "sources": rows,
    }


def resolve_active_speech_source(store: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Fail closed on hand-edited, malformed or unsupported persisted settings."""
    if not isinstance(store, Mapping):
        return None
    try:
        checked = _validate_stored_speech_sources(store)
    except ValueError:
        return None
    if not checked["enabled"]:
        return None
    return next(
        (dict(item) for item in checked["sources"]
         if item["id"] == checked["default_source_id"] and item["enabled"] and item["api_key"]),
        None,
    )


async def test_speech_source(
    draft: Mapping[str, Any],
    existing_store: Mapping[str, Any] | None = None,
    *,
    mode: str = "connect",
    ws_connect: Callable[..., Any] | None = None,
    http_post: Callable[..., Any] | None = None,
) -> SourceTestResult:
    """Probe the official wire. Sample means only a fixed silent PCM upload."""
    if mode not in ("connect", "sample"):
        raise ValueError("不支持的语音测试模式")

    billed = False
    target_host = DOUBAO_REALTIME_OFFICIAL_HOST

    def fail(kind: str, message: str, *, host: str | None = None):
        return SourceTestResult(
            ok=False,
            kind="speech",
            mode=mode,
            target_host=target_host if host is None else host,
            billed=billed,
            error_kind=kind,
            message=message,
        )

    try:
        if not isinstance(draft, Mapping):
            raise ValueError("语音草稿必须是对象")
        protocol = _speech_text(draft, "protocol", default=DOUBAO_REALTIME_PROTOCOL)
        if protocol not in SPEECH_PROTOCOLS:
            raise ValueError("语音协议不支持")
        raw_endpoint = _speech_text(draft, "endpoint", max_bytes=512)
        if protocol == DEEPSEEK_ASR_PROTOCOL:
            target_host = DEEPSEEK_ASR_OFFICIAL_HOST
            endpoint = deepseek_asr_endpoint(raw_endpoint)
            model = (
                _speech_text(draft, "model", default=DEEPSEEK_ASR_DEFAULT_MODEL)
                or DEEPSEEK_ASR_DEFAULT_MODEL
            )
            if model != DEEPSEEK_ASR_DEFAULT_MODEL:
                raise ValueError("不支持的 DeepSeek 语音模型")
            tier = _speech_text(draft, "tier", default=DOUBAO_DEFAULT_TIER) or DOUBAO_DEFAULT_TIER
            if tier not in DOUBAO_VALID_TIERS:
                raise ValueError("识别档位不合法")
        else:
            target_host = DOUBAO_REALTIME_OFFICIAL_HOST
            endpoint = speech_endpoint(raw_endpoint)
            model = (
                _speech_text(draft, "model", default=DOUBAO_DEFAULT_MODEL)
                or DOUBAO_DEFAULT_MODEL
            )
            tier = _speech_text(draft, "tier", default=DOUBAO_DEFAULT_TIER)
            if model != DOUBAO_DEFAULT_MODEL:
                raise ValueError("不支持的豆包实时语音模型")
            if tier not in DOUBAO_VALID_TIERS:
                raise ValueError("识别档位不合法")
        _speech_bool(draft, "autoPunctuate", "auto_punctuate", default=True)
        source_id = _speech_text(draft, "id", max_bytes=64)
        if source_id and not _SOURCE_ID_RE.fullmatch(source_id):
            raise ValueError("语音来源 ID 不合法")
        existing_map = (
            {
                item["id"]: item
                for item in _validate_stored_speech_sources(existing_store)["sources"]
            }
            if existing_store is not None else {}
        )
    except ValueError:
        return fail("protocol", "语音来源协议、地址、配置或草稿不合法", host="")
    try:
        secret = _speech_secret(
            _speech_text(draft, "apiKey", "api_key", max_bytes=4096),
            _speech_bool(draft, "clearApiKey", "clear_api_key", default=False),
            existing_map.get(source_id),
            protocol=protocol,
            endpoint=endpoint,
        )
    except ValueError:
        return fail("auth", "语音密钥不合法或不能沿用")
    if not secret:
        key_label = "DeepSeek API Key" if protocol == DEEPSEEK_ASR_PROTOCOL else "豆包语音 API Key"
        return fail("missing_key", f"请先填写{key_label}")

    if protocol == DEEPSEEK_ASR_PROTOCOL and mode != "sample":
        return fail("protocol", "DeepSeek ASR 不支持无音频握手，请明确选择静音样本测试")

    if not SPEECH_UPSTREAM_SLOTS.acquire():
        return fail("rate_limit", "语音服务并发已满，请稍后重试")
    try:
        if protocol == DEEPSEEK_ASR_PROTOCOL:
            # DeepSeek ASR has no separate handshake endpoint; probe with a fixed
            # 0.1s silent 16kHz mono PCM16 WAV (3200 bytes PCM + 44-byte header).
            billed = True
            sample_wav = encode_pcm16_wav(b"\x00" * 3200, sample_rate=16000)
            await transcribe_deepseek_asr(
                endpoint,
                secret,
                sample_wav,
                timeout_seconds=_TEST_TIMEOUT_SECONDS,
                http_post=http_post,
            )
            return SourceTestResult(
                ok=True,
                kind="speech",
                mode=mode,
                target_host=DEEPSEEK_ASR_OFFICIAL_HOST,
                billed=billed,
                message=(
                    "已向 DeepSeek ASR 上传 0.1 秒固定静音 WAV 并收到合法响应，"
                    "不表示识别准确率"
                ),
            )

        async with asyncio.timeout(_TEST_TIMEOUT_SECONDS):
            async with connect_speech_upstream(
                endpoint, secret, timeout_seconds=_TEST_TIMEOUT_SECONDS, ws_connect=ws_connect,
            ) as conn:
                await conn.send(speech_create_event(model, tier))
                first = decode_speech_event(await conn.recv())
                if first["type"] != "session.created":
                    return fail("protocol", "语音服务未正常建立会话")
                if mode == "sample":
                    # Never forward a browser-provided recording or text.
                    # This only validates audio upload, not recognition accuracy.
                    billed = True  # send attempted; upstream billing is unknown
                    await conn.send(speech_audio_event(b"\x00" * 2560))
                await conn.send(speech_close_event())
                for _ in range(128):
                    closed = decode_speech_event(await conn.recv())
                    if closed["type"] == "session.closed":
                        break
                    if closed["type"] in ("error", "session.failed"):
                        return fail("protocol", "语音服务返回异常")
                else:
                    return fail("protocol", "语音服务未正常关闭会话")
    except TimeoutError:
        return fail("network", "连接或关闭语音服务超时")
    except SpeechProtocolError:
        return fail("protocol", "语音服务消息格式异常")
    except Exception as exc:
        kind = connection_error_kind(exc)
        auth_msg = (
            "鉴权失败，请确认使用有效的 DeepSeek API Key"
            if protocol == DEEPSEEK_ASR_PROTOCOL
            else "鉴权失败，请确认使用豆包语音 Key"
        )
        messages = {
            "auth": auth_msg,
            "rate_limit": "语音服务限流，请稍后重试",
            "protocol": "语音服务协议异常或重定向被拒绝",
            "network": "无法连接或关闭语音服务",
        }
        return fail(kind, messages[kind])
    finally:
        SPEECH_UPSTREAM_SLOTS.release()

    suffix = "；档位按官方 delay 字段发送，自动标点未接线，计费以厂商实际规则为准"
    return SourceTestResult(
        ok=True, kind="speech", mode=mode, target_host=DOUBAO_REALTIME_OFFICIAL_HOST,
        billed=billed,
        message=(
            "已正常建立并关闭语音会话，未发送音频" if mode == "connect"
            else "已上传固定静音样帧并正常关闭，不表示识别准确率"
        ) + suffix,
    )


async def _request_search_sample(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, bytes]:
    """Cancellable single real probe, no redirects, total deadline and response byte cap."""
    import httpx2

    async with asyncio.timeout(timeout):
        async with (
            httpx2.AsyncClient(
                follow_redirects=False,
                timeout=httpx2.Timeout(timeout),
            ) as client,
            client.stream(method, url, headers=dict(headers), content=body) as response,
        ):
            status = response.status_code
            if not 200 <= status < 300:
                return status, b""
            content = bytearray()
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > _MAX_TEST_RESPONSE_BYTES:
                    raise ValueError("上游响应体超出测试大小上限")
                content.extend(chunk)
            return status, bytes(content)


async def _request_injected(
    requester: Callable[..., tuple[int, bytes]],
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, bytes]:
    # Only the synchronous dependency-injection seam needs a thread; wait for it to
    # settle before releasing a caller's concurrency guard on cancellation.
    task = asyncio.create_task(
        asyncio.to_thread(
            requester,
            method,
            url,
            headers=headers,
            body=body,
            timeout=timeout,
        )
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.shield(task)
        raise


def _safe_sample_text(value: str, secret: str, *, limit: int = 160) -> str:
    cleaned = " ".join(value.split())
    if secret:
        decoded = urllib.parse.unquote_plus(cleaned)
        if secret.casefold() in decoded.casefold() or secret.casefold() in cleaned.casefold():
            return "[已脱敏]"
    return cleaned[:limit]


async def test_search_source(
    draft: Mapping[str, Any],
    existing_store: Mapping[str, Any] | None = None,
    *,
    model_providers: Sequence[ProviderConfig] = (),
    http_requester: Callable[..., tuple[int, bytes]] | None = None,
    env: Mapping[str, str] | None = None,
) -> SourceTestResult:
    """Probe the same actual request/parser as runtime; credentials are never echoed."""
    import httpx2

    from xsgent.agent.tools import ToolError
    from xsgent.agent.web_search import build_search_request, parse_search_response

    source_id = str(draft.get("id") or "")
    old = next(
        (
            row
            for row in (existing_store or {}).get("sources") or ()
            if isinstance(row, Mapping) and row.get("id") == source_id
        ),
        None,
    )
    eff_env = os.environ if env is None else env
    try:
        row = _build_search_source(
            draft,
            old,
            model_providers,
            eff_env,
            require_key=True,
            probe=True,
        )
        config = resolve_search_source_config(row, model_providers, eff_env)
        request = build_search_request(config, _DEFAULT_TEST_QUERY, 1)
        host = search_origin(config.base_url)[1]
    except (ConfigError, ValueError, ToolError):
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host="",
            billed=False,
            error_kind="auth",
            message="搜索草稿的协议、地址或认证引用非法，请核对来源设置",
        )

    secret = config.api_key.get_secret_value() if config.api_key is not None else ""
    billed = config.provider != "searxng"
    headers = {"Accept": "application/json", "User-Agent": "xsgent/0.1", **request.headers}
    body = None
    if request.json_body is not None:
        headers.setdefault("Content-Type", "application/json")
        body = json.dumps(request.json_body, ensure_ascii=False).encode("utf8")

    def result(
        ok: bool,
        message: str,
        *,
        error: str = "",
        title: str = "",
        domain: str = "",
        empty: bool = False,
    ) -> SourceTestResult:
        return SourceTestResult(
            ok=ok,
            kind="search",
            mode="query",
            target_host=_safe_sample_text(host, secret),
            billed=billed,
            query=_DEFAULT_TEST_QUERY,
            message=message,
            error_kind=error,
            title=title,
            domain=domain,
            empty_result=empty,
        )

    try:
        kwargs = {
            "headers": headers,
            "body": body,
            "timeout": min(_TEST_TIMEOUT_SECONDS, config.timeout_seconds),
        }
        if http_requester is not None:
            status, content = await _request_injected(
                http_requester,
                request.method,
                request.url,
                **kwargs,
            )
        else:
            status, content = await _request_search_sample(
                request.method,
                request.url,
                **kwargs,
            )
    except (TimeoutError, httpx2.TimeoutException):
        return result(False, "搜索测试请求超时", error="network")
    except (OSError, httpx2.HTTPError):
        return result(False, "搜索测试网络失败", error="network")
    except ValueError:
        return result(False, "搜索测试响应体或协议非法", error="protocol")
    if not 200 <= status < 300:
        if status in (401, 403):
            return result(False, f"鉴权失败（HTTP {status}）", error="auth")
        if status == 429:
            return result(False, "触发上游限流（HTTP 429）", error="rate_limit")
        if 300 <= status < 400:
            return result(False, f"拒绝跟随重定向（HTTP {status}）", error="protocol")
        return result(False, f"上游返回异常状态码 HTTP {status}", error="protocol")
    if len(content) > _MAX_TEST_RESPONSE_BYTES:
        return result(False, "上游响应体超出测试大小上限", error="protocol")
    try:
        hits = parse_search_response(config, status, content, endpoint=request.url, limit=1)
    except (ToolError, ValueError):
        return result(False, "上游未返回有效的搜索协议结果", error="protocol")
    if not hits:
        return result(True, "测试通过（协议返回空结果）", empty=True)
    hit = hits[0]
    title = _safe_sample_text(hit.title, secret)
    domain = _safe_sample_text(urlsplit(hit.url).hostname or "", secret)
    return result(True, "测试通过，收到有效搜索结果", title=title, domain=domain)
