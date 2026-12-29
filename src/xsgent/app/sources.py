"""语音与搜索多来源管理、校验、脱敏回显与服务端探测（0045）。

分层约束：本模块属于 L3（``xsgent.app``），仅依赖标准库、L0（``xsgent.config``）
与通用网络库（``httpx`` / ``websockets``），严禁导入 ``xsgent.web``。
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from xsgent.app.speech_transport import (
    DOUBAO_REALTIME_OFFICIAL_HOST,
    DOUBAO_REALTIME_WSS_URL,
    SPEECH_UPSTREAM_SLOTS,
    SpeechProtocolError,
    connect_speech_upstream,
    connection_error_kind,
    decode_speech_event,
    speech_endpoint,
    speech_key,
)
from xsgent.config import (
    DEFAULT_WEB_SEARCH_MODEL,
    MAX_SPEECH_SOURCES,
    MAX_SPEECH_SOURCES_STORE_BYTES,
    ProviderConfig,
    has_web_search_config_toml,
    secret_preview,
)

SPEECH_SOURCES_SCHEMA_VERSION = 1
SEARCH_SOURCES_SCHEMA_VERSION = 2

DOUBAO_REALTIME_PROTOCOL = "doubao-asr-realtime"
DOUBAO_DEFAULT_MODEL = "seed-asr-realtime-2.0"
DOUBAO_DEFAULT_TIER = "medium"
DOUBAO_VALID_TIERS: frozenset[str] = frozenset({"fast", "medium", "accurate"})

SPEECH_PROTOCOLS: frozenset[str] = frozenset({DOUBAO_REALTIME_PROTOCOL})
SEARCH_PROTOCOLS: frozenset[str] = frozenset(
    {"deepseek", "deepseek-official", "tavily", "brave", "serper", "searxng"}
)

_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TEST_TIMEOUT_SECONDS = 12.0
_MAX_TEST_RESPONSE_BYTES = 256 * 1024
_DEFAULT_TEST_QUERY = "Python"

_SEARCH_PROTOCOL_DEFAULT_ENDPOINTS: dict[str, str] = {
    "deepseek": "https://api.deepseek.com/v1",
    "deepseek-official": "https://api.deepseek.com/v1",
    "tavily": "https://api.tavily.com/search",
    "brave": "https://api.search.brave.com/res/v1/web/search",
    "serper": "https://google.serper.dev/search",
    "searxng": "",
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
        }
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

    if not url:
        default_ep = _SEARCH_PROTOCOL_DEFAULT_ENDPOINTS.get(protocol, "")
        if default_ep:
            url = default_ep
        elif protocol == "searxng":
            raise ValueError("SearXNG 搜索来源必须填写实例地址")
    parsed = urlsplit(url)
    allowed_schemes = ("https", "http")
    if parsed.scheme not in allowed_schemes or not parsed.hostname:
        raise ValueError(f"来源地址不合法：{raw!r}")
    if parsed.username or parsed.password:
        raise ValueError("来源地址不得内嵌用户名或密码")
    return url, parsed.hostname.lower()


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


def _speech_secret(
    incoming: str, clear: bool, existing: Mapping[str, Any] | None,
) -> str:
    if clear:
        return ""
    if incoming:
        return speech_key(incoming)
    if existing is None:
        return ""
    # A hand-edited or old invalid endpoint must not donate its saved key.
    if existing.get("protocol") != DOUBAO_REALTIME_PROTOCOL:
        raise ValueError("语音来源协议不合法，禁止沿用旧密钥")
    if existing.get("endpoint") != DOUBAO_REALTIME_WSS_URL:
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
        if protocol != DOUBAO_REALTIME_PROTOCOL:
            raise ValueError("不支持的语音协议")
        endpoint = speech_endpoint(_speech_text(entry, "endpoint", max_bytes=512))
        model = _speech_text(entry, "model", default=DOUBAO_DEFAULT_MODEL) or DOUBAO_DEFAULT_MODEL
        tier = _speech_text(entry, "tier", default=DOUBAO_DEFAULT_TIER)
        if tier not in DOUBAO_VALID_TIERS:
            raise ValueError("不支持的识别档位")
        auto_punctuate = _speech_bool(entry, "autoPunctuate", "auto_punctuate", default=True)
        item_enabled = _speech_bool(entry, "enabled", default=True)
        api_key_name = _speech_text(entry, "apiKeyName", "api_key_name", max_bytes=256)
        incoming_key = _speech_text(entry, "apiKey", "api_key", max_bytes=4096)
        clear_key = _speech_bool(entry, "clearApiKey", "clear_api_key", default=False)
        secret = _speech_secret(incoming_key, clear_key, existing_map.get(source_id))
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
        if (
            not isinstance(row, Mapping)
            or row.get("endpoint") != DOUBAO_REALTIME_WSS_URL
            or row.get("protocol") != DOUBAO_REALTIME_PROTOCOL
        ):
            raise ValueError("已保存语音来源端点或协议不合法")
    return validate_speech_sources(store)


def validate_search_sources(
    raw: Any,
    existing_store: Mapping[str, Any] | None = None,
    *,
    model_providers: Sequence[ProviderConfig] = (),
) -> dict[str, Any]:
    """校验并规范化搜索来源列表，返回可直接落盘到 ``web-search.json``（v2）的字典。"""
    if not isinstance(raw, Mapping):
        raise ValueError("搜索来源配置必须是对象")

    existing_map: dict[str, Mapping[str, Any]] = {}
    if isinstance(existing_store, Mapping):
        for item in existing_store.get("sources") or ():
            if isinstance(item, Mapping) and isinstance(item.get("id"), str):
                existing_map[item["id"]] = item

    provider_ids = {p.id for p in model_providers}
    enabled = bool(_pick(raw, "enabled", default=False))
    default_id = str(_pick(raw, "defaultSourceId", "default_source_id", default="") or "").strip()
    raw_sources = _pick(raw, "sources", default=[])
    if not isinstance(raw_sources, list):
        raise ValueError("搜索来源列表必须是数组")

    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_sources):
        if not isinstance(entry, Mapping):
            raise ValueError(f"第 {idx + 1} 条搜索来源必须是对象")
        source_id = str(entry.get("id") or "").strip()
        if not _SOURCE_ID_RE.fullmatch(source_id):
            raise ValueError(f"搜索来源 ID 不合法：{source_id!r}")
        if source_id in seen_ids:
            raise ValueError(f"搜索来源 ID 重复：{source_id!r}")
        seen_ids.add(source_id)

        name = str(entry.get("name") or "").strip()
        if not name:
            raise ValueError(f"搜索来源 {source_id!r} 缺少昵称")
        company = str(entry.get("company") or "自定义").strip() or "自定义"
        protocol = str(entry.get("protocol") or "").strip().lower()
        if protocol not in SEARCH_PROTOCOLS:
            raise ValueError(f"不支持的搜索协议：{protocol!r}")

        endpoint_raw = str(entry.get("endpoint") or "").strip()
        endpoint, host = _normalize_endpoint(endpoint_raw, protocol=protocol, kind="search")

        provider_ref = str(_pick(entry, "providerRef", "provider_ref", default="") or "").strip()
        if provider_ref:
            if protocol not in ("deepseek", "deepseek-official"):
                raise ValueError(f"搜索协议 {protocol!r} 不支持引用模型来源")
            if provider_ids and provider_ref not in provider_ids:
                raise ValueError(f"搜索来源「{name}」引用的模型来源不存在：{provider_ref!r}")

        item_enabled = bool(_pick(entry, "enabled", default=True))
        api_key_name = str(_pick(entry, "apiKeyName", "api_key_name", default="") or "").strip()
        incoming_key = str(_pick(entry, "apiKey", "api_key", default="") or "")
        clear_key = bool(_pick(entry, "clearApiKey", "clear_api_key", default=False))
        model = str(entry.get("model") or "").strip()
        if protocol in ("deepseek", "deepseek-official") and not model:
            model = DEFAULT_WEB_SEARCH_MODEL

        secret = _resolve_secret(
            incoming_key=incoming_key,
            clear_key=clear_key,
            existing=existing_map.get(source_id),
            new_protocol=protocol,
            new_host=host,
            label=f"搜索来源「{name}」",
        )
        normalized.append(
            {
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
            }
        )

    if default_id:
        match = next((s for s in normalized if s["id"] == default_id), None)
        if match is None:
            raise ValueError(f"默认搜索来源不存在：{default_id!r}")
        if enabled and not match["enabled"]:
            raise ValueError(f"默认搜索来源「{match['name']}」已停用，请先启用或更换默认项")
    elif enabled and normalized:
        raise ValueError("启用网页搜索前必须选择一个默认搜索来源")

    return {
        "schema_version": SEARCH_SOURCES_SCHEMA_VERSION,
        "enabled": enabled,
        "default_source_id": default_id,
        "sources": normalized,
    }


def check_model_provider_references(
    new_providers: Sequence[ProviderConfig],
    search_sources_store: Mapping[str, Any] | None,
) -> None:
    """删除模型来源前校验是否被启用中/默认的搜索来源引用。"""
    if not isinstance(search_sources_store, Mapping):
        return
    if not search_sources_store.get("enabled"):
        return
    default_id = str(search_sources_store.get("default_source_id") or "").strip()
    if not default_id:
        return
    provider_ids = {p.id for p in new_providers}
    for src in search_sources_store.get("sources") or ():
        if not isinstance(src, Mapping) or src.get("id") != default_id:
            continue
        ref = str(src.get("provider_ref") or "").strip()
        if ref and ref not in provider_ids:
            raise ValueError(
                f"模型来源 {ref!r} 正被默认搜索来源「{src.get('name', default_id)}」引用，"
                "请先切换或解绑搜索来源后再删除"
            )


def redacted_speech_sources_payload(store: Mapping[str, Any] | None) -> dict[str, Any]:
    """返回脱敏后的语音来源前端展示结构（绝不回传原始密钥）。"""
    data = _validate_stored_speech_sources(store) if isinstance(store, Mapping) else {}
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
                "protocol": str(item.get("protocol") or DOUBAO_REALTIME_PROTOCOL),
                "endpoint": str(item.get("endpoint") or DOUBAO_REALTIME_WSS_URL),
                "model": str(item.get("model") or DOUBAO_DEFAULT_MODEL),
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
    if env and any(k.startswith("XSGENT_WEB_SEARCH_") and env.get(k, "").strip() for k in env):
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
) -> SourceTestResult:
    """Probe the official wire. Sample means only a fixed silent PCM upload."""
    if mode not in ("connect", "sample"):
        raise ValueError("不支持的语音测试模式")

    billed = False

    def fail(kind: str, message: str, *, host: str = DOUBAO_REALTIME_OFFICIAL_HOST):
        return SourceTestResult(
            ok=False, kind="speech", mode=mode, target_host=host, billed=billed,
            error_kind=kind, message=message,
        )

    try:
        if not isinstance(draft, Mapping):
            raise ValueError("语音草稿必须是对象")
        protocol = _speech_text(draft, "protocol", default=DOUBAO_REALTIME_PROTOCOL)
        if protocol != DOUBAO_REALTIME_PROTOCOL:
            raise ValueError("语音协议不支持")
        endpoint = speech_endpoint(_speech_text(draft, "endpoint", max_bytes=512))
        model = _speech_text(draft, "model", default=DOUBAO_DEFAULT_MODEL) or DOUBAO_DEFAULT_MODEL
        tier = _speech_text(draft, "tier", default=DOUBAO_DEFAULT_TIER)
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
        )
    except ValueError:
        return fail("auth", "语音密钥不合法或不能沿用")
    if not secret:
        return fail("missing_key", "请先填写豆包语音 API Key")

    if not SPEECH_UPSTREAM_SLOTS.acquire():
        return fail("rate_limit", "语音服务并发已满，请稍后重试")
    try:
        async with asyncio.timeout(_TEST_TIMEOUT_SECONDS):
            async with connect_speech_upstream(
                endpoint, secret, timeout_seconds=_TEST_TIMEOUT_SECONDS, ws_connect=ws_connect,
            ) as conn:
                await conn.send(json.dumps({
                    "type": "session.create", "model": model,
                    "audio": {"format": "pcm", "sample_rate": 16000, "channels": 1},
                }))
                first = decode_speech_event(await conn.recv())
                if first["type"] != "session.created":
                    return fail("protocol", "语音服务未正常建立会话")
                if mode == "sample":
                    import base64

                    # Never forward a browser-provided recording or text.
                    # This only validates audio upload, not recognition accuracy.
                    billed = True  # send attempted; upstream billing is unknown
                    await conn.send(json.dumps({
                        "type": "input_audio_buffer.append",
                        "audio": base64.b64encode(b"\x00" * 2560).decode("ascii"),
                    }))
                await conn.send(json.dumps({"type": "session.close"}))
                for _ in range(128):
                    closed = decode_speech_event(await conn.recv())
                    if closed["type"] == "session.closed":
                        break
                    if closed["type"] == "error":
                        return fail("protocol", "语音服务返回异常")
                else:
                    return fail("protocol", "语音服务未正常关闭会话")
    except TimeoutError:
        return fail("network", "连接或关闭语音服务超时")
    except SpeechProtocolError:
        return fail("protocol", "语音服务消息格式异常")
    except Exception as exc:
        kind = connection_error_kind(exc)
        messages = {
            "auth": "鉴权失败，请确认使用豆包语音 Key",
            "rate_limit": "语音服务限流，请稍后重试",
            "protocol": "语音服务协议异常或重定向被拒绝",
            "network": "无法连接或关闭语音服务",
        }
        return fail(kind, messages[kind])
    finally:
        SPEECH_UPSTREAM_SLOTS.release()

    suffix = "；识别档位与自动标点未接线，计费以厂商实际规则为准"
    return SourceTestResult(
        ok=True, kind="speech", mode=mode, target_host=DOUBAO_REALTIME_OFFICIAL_HOST,
        billed=billed,
        message=(
            "已正常建立并关闭语音会话，未发送音频" if mode == "connect"
            else "已上传固定静音样帧并正常关闭，不表示识别准确率"
        ) + suffix,
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒绝跟随任何 HTTP 重定向，防止密钥转发到第三方主机。"""

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def _default_http_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read(_MAX_TEST_RESPONSE_BYTES + 1)
            return status, raw
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""


async def test_search_source(
    draft: Mapping[str, Any],
    existing_store: Mapping[str, Any] | None = None,
    *,
    model_providers: Sequence[ProviderConfig] = (),
    http_requester: Callable[..., tuple[int, bytes]] | None = None,
) -> SourceTestResult:
    """用未保存的搜索草稿发起一次有界公开词测试，不落盘、不转发重定向密钥。"""
    existing_map = {
        str(s.get("id")): s
        for s in ((existing_store or {}).get("sources") or ())
        if isinstance(s, Mapping) and s.get("id")
    }
    source_id = str(draft.get("id") or "").strip()
    protocol = str(draft.get("protocol") or "").strip().lower()
    if protocol not in SEARCH_PROTOCOLS:
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host="",
            billed=False,
            error_kind="protocol",
            message=f"不支持的搜索协议：{protocol}",
        )
    try:
        endpoint, host = _normalize_endpoint(
            str(draft.get("endpoint") or ""), protocol=protocol, kind="search"
        )
    except ValueError as exc:
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host="",
            billed=False,
            error_kind="protocol",
            message=str(exc),
        )

    provider_ref = str(_pick(draft, "providerRef", "provider_ref", default="") or "").strip()
    secret = ""
    if provider_ref:
        matched = next((p for p in model_providers if p.id == provider_ref), None)
        if matched is None:
            return SourceTestResult(
                ok=False,
                kind="search",
                mode="query",
                target_host=host,
                billed=False,
                error_kind="auth",
                message=f"引用的模型来源不存在：{provider_ref}",
            )
        secret = matched.api_key.get_secret_value().strip() if matched.api_key is not None else ""
        if not str(draft.get("endpoint") or "").strip():
            endpoint = matched.base_url.rstrip("/")
            host = (urlsplit(endpoint).hostname or "").lower()
    else:
        try:
            secret = _resolve_secret(
                incoming_key=str(_pick(draft, "apiKey", "api_key", default="") or ""),
                clear_key=bool(_pick(draft, "clearApiKey", "clear_api_key", default=False)),
                existing=existing_map.get(source_id),
                new_protocol=protocol,
                new_host=host,
                label="搜索草稿",
            )
        except ValueError as exc:
            return SourceTestResult(
                ok=False,
                kind="search",
                mode="query",
                target_host=host,
                billed=False,
                error_kind="auth",
                message=str(exc),
            )

    if protocol != "searxng" and not secret:
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host=host,
            billed=False,
            error_kind="missing_key",
            message="该搜索协议需要 API Key",
        )

    billed = protocol != "searxng"
    method = "GET"
    url = endpoint
    headers: dict[str, str] = {"Accept": "application/json"}
    body_bytes: bytes | None = None

    if protocol == "tavily":
        method = "POST"
        headers["Content-Type"] = "application/json"
        body_bytes = json.dumps(
            {"api_key": secret, "query": _DEFAULT_TEST_QUERY, "max_results": 1}
        ).encode("utf-8")
    elif protocol == "brave":
        qs = urllib.parse.urlencode({"q": _DEFAULT_TEST_QUERY, "count": 1})
        url = f"{endpoint}?{qs}"
        headers["X-Subscription-Token"] = secret
    elif protocol == "serper":
        method = "POST"
        headers["Content-Type"] = "application/json"
        headers["X-API-KEY"] = secret
        body_bytes = json.dumps({"q": _DEFAULT_TEST_QUERY, "num": 1}).encode("utf-8")
    elif protocol == "searxng":
        qs = urllib.parse.urlencode({"q": _DEFAULT_TEST_QUERY, "format": "json"})
        url = f"{endpoint.rstrip('/')}/search?{qs}"
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
    else:
        url = f"{endpoint.rstrip('/')}/models"
        headers["Authorization"] = f"Bearer {secret}"

    requester = http_requester or _default_http_request
    try:
        status_code, content = await asyncio.to_thread(
            requester,
            method,
            url,
            headers=headers,
            body=body_bytes,
            timeout=_TEST_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host=host,
            billed=billed,
            error_kind="network",
            query=_DEFAULT_TEST_QUERY,
            message="搜索测试请求超时",
        )
    except OSError as exc:
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host=host,
            billed=billed,
            error_kind="network",
            query=_DEFAULT_TEST_QUERY,
            message=f"搜索测试网络失败：{type(exc).__name__}",
        )

    if 300 <= status_code < 400:
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host=host,
            billed=billed,
            error_kind="protocol",
            query=_DEFAULT_TEST_QUERY,
            message=f"目标返回重定向（HTTP {status_code}），为防止密钥泄露已拒绝跟随",
        )
    if status_code in (401, 403):
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host=host,
            billed=billed,
            error_kind="auth",
            query=_DEFAULT_TEST_QUERY,
            message=f"鉴权失败（HTTP {status_code}）",
        )
    if status_code == 429:
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host=host,
            billed=billed,
            error_kind="rate_limit",
            query=_DEFAULT_TEST_QUERY,
            message="触发上游限流（HTTP 429）",
        )
    if status_code >= 400:
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host=host,
            billed=billed,
            error_kind="protocol",
            query=_DEFAULT_TEST_QUERY,
            message=f"上游返回异常状态码 HTTP {status_code}",
        )
    if len(content) > _MAX_TEST_RESPONSE_BYTES:
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host=host,
            billed=billed,
            error_kind="protocol",
            query=_DEFAULT_TEST_QUERY,
            message="上游响应体超出测试大小上限",
        )

    try:
        body = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return SourceTestResult(
            ok=False,
            kind="search",
            mode="query",
            target_host=host,
            billed=billed,
            error_kind="protocol",
            query=_DEFAULT_TEST_QUERY,
            message="上游响应不是有效 JSON",
        )

    title, domain, empty = _extract_search_sample(protocol, body)
    return SourceTestResult(
        ok=True,
        kind="search",
        mode="query",
        target_host=host,
        billed=billed,
        query=_DEFAULT_TEST_QUERY,
        title=title,
        domain=domain,
        empty_result=empty,
        message="测试通过（返回空结果，鉴权正常）"
        if empty
        else f"测试通过：{title or host}（{domain or host}）",
    )


def _extract_search_sample(protocol: str, body: Any) -> tuple[str, str, bool]:
    if not isinstance(body, Mapping):
        return "", "", True
    items: list[Any] = []
    if protocol == "tavily" or protocol == "searxng":
        items = list(body.get("results") or [])
    elif protocol == "brave":
        web = body.get("web")
        if isinstance(web, Mapping):
            items = list(web.get("results") or [])
    elif protocol == "serper":
        items = list(body.get("organic") or [])
    else:
        data = body.get("data")
        if isinstance(data, list) and data:
            first_model = data[0]
            mid = str(first_model.get("id") or "") if isinstance(first_model, Mapping) else ""
            return mid or "models", "api.deepseek.com", False
        return "", "", True

    if not items or not isinstance(items[0], Mapping):
        return "", "", True
    first = items[0]
    title = str(first.get("title") or "").strip()
    url = str(first.get("url") or first.get("link") or "").strip()
    domain = (urlsplit(url).hostname or "").lower() if url else ""
    return title, domain, False
