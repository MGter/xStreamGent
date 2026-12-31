"""L0 运行时 LLM 隐私脱敏代理核心（设计 0047 批次 47-C）。

纯函数与无 IO 内存作用域，严格位于 L0（仅依赖标准库与 ``xsgent.redact_engine``）：
- ``PrivacyPolicySnapshot``：单次请求不可变策略快照（默认关闭，开启时默认脱敏 Project 标题）；
- ``PrivacyScope``：会话/进程级仅内存短码作用域，支持 generation 轮换与精确反查；
- ``transform_outbound_request``：在协议序列化之前脱敏消息与工具定义，保留协议结构字段，
  遇到不支持的非文本附件（图片/音频/文件/base64）或扫描器超限时 Fail-closed；
- ``StreamRehydrator``：语法受限的流式展示还原器，仅还原当前作用域签发的合法别名，
  绝不触碰 L1 ``<REDACTED:...>`` 占位符或未知占位符。
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from xsgent.privacy_alias import ALIAS_EXACT_RE, MAX_ALIAS_TOKEN_LEN
from xsgent.privacy_identity import LocalUserPrivacyIdentity
from xsgent.redact_engine import (
    CustomRegexRule,
    CustomTermRule,
    RedactionError,
    RedactionPolicySnapshot,
    RedactionScope,
    collect_credential_values,
    is_sensitive_field,
    normalize_field_name,
    redact,
)
from xsgent.redaction_categories import SECRET_REDACTION_CATEGORIES, canonical_redaction_category

# 统一从 L0 privacy_alias 派生缓冲窗口与完整锚定正则
_MAX_ALIAS_LEN = MAX_ALIAS_TOKEN_LEN
_RE_EXACT_ALIAS = ALIAS_EXACT_RE
_SEGMENT_CACHE_SCHEMA_REVISION = "v2.2-seg-1"
_MAX_SEGMENT_CACHE_ENTRIES = 1024
_MAX_SEGMENT_CACHE_BYTES = 16 * 1024 * 1024
_RE_DATA_BINARY_URL = re.compile(
    r"data:[^,\s]*;base64,",
    re.I,
)
# 协议控制与签名字段：绝不改写
_PROTECTED_MESSAGE_KEYS: frozenset[str] = frozenset(
    {
        "role",
        "id",
        "call_id",
        "tool_call_id",
        "type",
        "name",
        "finish_reason",
        "encrypted_content",
        "signature",
        "thought_signature",
        "reasoning_signature",
        "index",
    }
)


class PrivacyProxyError(ValueError):
    """隐私代理 Fail-closed 异常（绝不在消息中携带敏感原文）。"""

    def __init__(self, message: str, *, code: str = "PRIVACY_OUTBOUND_BLOCKED") -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class PrivacyPolicySnapshot:
    """不可变运行时隐私代理策略快照。"""

    enabled: bool = False
    profile: Literal["standard", "strict"] = "strict"
    mask_secrets: bool = True
    mask_project_titles: bool = True
    mask_workspaces: bool = True
    mask_paths: bool = True
    mask_emails: bool = True
    mask_urls: bool = True
    mask_hosts: bool = True
    mask_ips: bool = True
    mask_private_ipv4: bool | None = None
    mask_private_ipv6: bool | None = None
    mask_link_local: bool | None = None
    mask_cgnat: bool | None = None
    mask_macs: bool | None = None
    mask_ssh_identities: bool | None = None
    mask_labeled_pii: bool = True
    preserve_url_structure: bool = True
    mask_custom_terms: bool = True
    providers: tuple[str, ...] = ()
    workspaces: tuple[str, ...] = field(default=(), repr=False)
    project_titles: tuple[str, ...] = field(default=(), repr=False)
    custom_terms: tuple[CustomTermRule, ...] = field(default=(), repr=False)
    custom_regexes: tuple[CustomRegexRule, ...] = field(default=(), repr=False)
    home_dir: str = field(default="", repr=False)
    keep_safe_stats: bool = True
    rehydrate_display_stream: bool = True
    config_revision: str = ""

    def applies_to_provider(self, provider: str) -> bool:
        if not self.enabled:
            return False
        if not self.providers:
            return True
        norm = (provider or "").strip().lower()
        return norm in {p.strip().lower() for p in self.providers if p.strip()}

    def to_redaction_policy(self) -> RedactionPolicySnapshot:
        strict_default = self.profile == "strict"
        return RedactionPolicySnapshot(
            profile=self.profile,
            mask_secrets=True,  # 开启代理时 L1 强制开启
            mask_project_titles=self.mask_project_titles,
            mask_paths=self.mask_paths,
            mask_emails=self.mask_emails,
            mask_urls=self.mask_urls,
            mask_hosts=self.mask_hosts,
            mask_ips=self.mask_ips,
            mask_private_ipv4=self.mask_private_ipv4,
            mask_private_ipv6=self.mask_private_ipv6,
            mask_link_local=self.mask_link_local,
            mask_cgnat=self.mask_cgnat,
            mask_macs=strict_default if self.mask_macs is None else self.mask_macs,
            mask_ssh_identities=(
                strict_default if self.mask_ssh_identities is None else self.mask_ssh_identities
            ),
            mask_labeled_pii=self.mask_labeled_pii,
            preserve_url_structure=self.preserve_url_structure,
            mask_custom_terms=self.mask_custom_terms,
            workspaces=self.workspaces if self.mask_workspaces else (),
            project_titles=self.project_titles,
            custom_terms=self.custom_terms,
            custom_regexes=self.custom_regexes,
            home_dir=self.home_dir,
            revision=self.config_revision,
        )


@dataclass(frozen=True, slots=True)
class _CachedSegment:
    """Layer A 脱敏段缓存条目（仅存脱敏后结果、计数与必要别名元数据，绝不绑定接收方授权）。"""

    value: Any
    counts: tuple[tuple[str, int], ...]
    issued_aliases: frozenset[str]
    alias_entries: tuple[tuple[str, str, str], ...]  # (category, raw_value, canonical_value)


class _SegmentCache:
    """有界 LRU Layer A 脱敏段缓存（线程安全，可跨同身份接收方复用）。"""

    def __init__(
        self,
        max_entries: int = _MAX_SEGMENT_CACHE_ENTRIES,
        max_bytes: int = _MAX_SEGMENT_CACHE_BYTES,
    ) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(16, int(max_entries))
        self._entries: OrderedDict[bytes, tuple[_CachedSegment, int]] = OrderedDict()
        self._max_bytes = max(1024, max_bytes)
        self._bytes = 0
        self._last_env_fp: bytes | None = None

    def check_env_fingerprint(self, env_fp: bytes) -> int:
        """返回因策略/known-secrets 变化产生的失效计数（0 或 1）。"""
        with self._lock:
            if self._last_env_fp is not None and self._last_env_fp != env_fp:
                self._entries.clear()
                self._bytes = 0
                self._last_env_fp = env_fp
                return 1
            self._last_env_fp = env_fp
            return 0

    def get(self, key: bytes) -> _CachedSegment | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            return entry[0] if entry is not None else None

    def put(self, key: bytes, entry: _CachedSegment) -> None:
        # Conservative size budget includes sanitized JSON and reverse mapping
        # metadata; oversized entries are never retained.
        size = (
            len(
                json.dumps(
                    [entry.value, entry.counts, sorted(entry.issued_aliases), entry.alias_entries],
                    ensure_ascii=True,
                ).encode("utf-8")
            )
            * 3
            + 512
        )
        if size > self._max_bytes:
            return
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= old[1]
            self._entries[key] = (entry, size)
            self._bytes += size
            while len(self._entries) > self._max_entries or self._bytes > self._max_bytes:
                _, (_, removed_bytes) = self._entries.popitem(last=False)
                self._bytes -= removed_bytes

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0
            self._last_env_fp = None


class PrivacyScope:
    """三层分离的隐私代理作用域：MachineAliasIdentity / LocalSessionMapping / ReceiverGrant。"""

    def __init__(
        self,
        *,
        scope_id: str | None = None,
        key: bytes | None = None,
        identity: LocalUserPrivacyIdentity | None = None,
        segment_cache: _SegmentCache | None = None,
    ) -> None:
        self.scope_id: str = scope_id or f"proxy-{uuid.uuid4().hex[:12]}"
        self._lock = threading.RLock()
        self._identity: LocalUserPrivacyIdentity | None = identity
        self._generation: int = identity.key_generation if identity is not None else 1
        self._root_key = (
            bytes(identity.key)
            if identity is not None
            else (key if key is not None else secrets.token_bytes(32))
        )
        self._partitions: dict[bytes, PrivacyScope] = {}
        self._accepted_aliases: set[str] = set()
        self.chat_reasoning: dict[str, str] = {}
        self.protocol_states: dict[str, dict[str, Any]] = {}
        self._segment_cache: _SegmentCache = (
            segment_cache if segment_cache is not None else _SegmentCache()
        )
        self._engine_scope = RedactionScope(
            key=None if identity is not None else self._root_key,
            identity=identity,
            purpose="proxy",
            scope_id=f"{self.scope_id}:g{self._generation}",
        )

    @property
    def identity(self) -> LocalUserPrivacyIdentity | None:
        return self._identity

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def engine_scope(self) -> RedactionScope:
        with self._lock:
            return self._engine_scope

    def partition(
        self,
        provider_id: str,
        endpoint: str,
        credential: str,
        protocol: str,
        *,
        session_id: str = "",
    ) -> PrivacyScope:
        """ReceiverGrant 分区：隔离授权与协议状态；有持久身份时共享别名派生与 Layer A 缓存。"""
        payload = json.dumps(
            [session_id, provider_id, endpoint, credential, protocol], ensure_ascii=False
        )
        with self._lock:
            recv_id = hmac.digest(self._root_key, payload.encode(), "sha256")
            child = self._partitions.get(recv_id)
            if child is None:
                # Limit retained receiver endpoints rather than ever recycling a live scope.
                if len(self._partitions) >= 64:
                    raise PrivacyProxyError(
                        "Privacy receiver scope limit exceeded", code="PRIVACY_LIMIT"
                    )
                if self._identity is not None:
                    # 0047-RC v2.2：同 OS 用户切换模型产出一致别名，授权状态严格隔离
                    child = PrivacyScope(
                        identity=self._identity,
                        scope_id=f"{self.scope_id}:receiver:{recv_id.hex()[:24]}",
                        segment_cache=self._segment_cache,
                    )
                else:
                    # 兼容无持久身份的临时会话作用域
                    child = PrivacyScope(
                        key=hmac.digest(self._root_key, b"receiver:" + recv_id, "sha256"),
                        scope_id=f"{self.scope_id}:receiver:{recv_id.hex()[:24]}",
                    )
                self._partitions[recv_id] = child
            return child

    def reset(
        self,
        *,
        reason: str = "manual",
        new_identity: LocalUserPrivacyIdentity | None = None,
    ) -> dict[str, Any]:
        """递增授权 generation 并清空缓存；持久身份仅在显式传入新身份时轮换。"""
        with self._lock:
            old_gen = self._generation
            self._generation += 1
            for child in self._partitions.values():
                child.reset(reason=reason, new_identity=new_identity)
            self._partitions.clear()
            self._accepted_aliases.clear()
            self.chat_reasoning.clear()
            self.protocol_states.clear()
            self._segment_cache.clear()
            if new_identity is not None:
                self._identity = new_identity
                self._root_key = bytes(new_identity.key)
                self._generation = max(self._generation, new_identity.key_generation)
            elif self._identity is None:
                self._root_key = secrets.token_bytes(32)
            # Clearing authorization is not rotation of a persistent OS key.
            self._engine_scope = RedactionScope(
                key=None if self._identity is not None else self._root_key,
                identity=self._identity,
                purpose="proxy",
                scope_id=f"{self.scope_id}:g{self._generation}",
            )
            new_gen = self._generation
        return {
            "type": "privacy/scope_reset",
            "scope_id": self.scope_id,
            "previous_generation": old_gen,
            "generation": new_gen,
            "reason": reason,
            "timestamp": time.time(),
        }

    def resolve_alias(
        self,
        alias: str,
        *,
        expected_generation: int | None = None,
        issued_aliases: AbstractSet[str] | None = None,
    ) -> str | None:
        """精确反查当前作用域已签发别名；generation 不匹配或未知别名返回 None。"""
        with self._lock:
            if expected_generation is not None and expected_generation != self._generation:
                return None
            return self._engine_scope.resolve_exact(alias, issued_aliases=issued_aliases)

    def confirm_issued(self, aliases: AbstractSet[str], generation: int) -> None:
        with self._lock:
            if generation == self._generation:
                self._accepted_aliases.update(aliases)

    def confirmed_aliases(self, generation: int) -> frozenset[str]:
        with self._lock:
            return (
                frozenset(self._accepted_aliases) if generation == self._generation else frozenset()
            )

    def has_alias(self, alias: str) -> bool:
        return self.resolve_alias(alias) is not None


@dataclass(frozen=True, slots=True)
class RequestView:
    """单次出站请求脱敏结果与安全统计视图（零原文）。"""

    request_id: str
    attempt_id: str
    call_site: str
    provider: str
    protocol: str
    scope_generation: int
    redacted_messages: list[dict[str, Any]]
    redacted_tools: list[dict[str, Any]] | None
    counts: dict[str, int]
    total_hits: int
    secret_hits: int
    project_hits: int
    issued_aliases: frozenset[str] = field(default_factory=frozenset)
    safe_events: tuple[dict[str, Any], ...] = ()
    redacted_response_format: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class CallPrivacyBinding:
    scope: PrivacyScope
    generation: int
    issued_aliases: frozenset[str]


@dataclass(frozen=True, slots=True)
class ActivePrivacyContext:
    """通过 ContextVar 在主循环与旁路辅助调用之间透传的隐私代理上下文。"""

    policy: PrivacyPolicySnapshot
    scope: PrivacyScope
    call_site: str = "main_turn"
    event_sink: Callable[[dict[str, Any]], None] | None = None
    session_id: str = ""
    _bindings: dict[str, CallPrivacyBinding | None] = field(
        default_factory=dict, repr=False, compare=False
    )
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def bind_calls(self, call_ids: Sequence[str], binding: CallPrivacyBinding) -> None:
        with self._lock:
            for call_id in call_ids:
                # A reused call id is ambiguous: neither response can authorize restoration.
                self._bindings[call_id] = None if call_id in self._bindings else binding

    def binding_for(self, call_id: str) -> CallPrivacyBinding | None:
        with self._lock:
            return self._bindings.get(call_id)


ACTIVE_PRIVACY_CONTEXT: contextvars.ContextVar[ActivePrivacyContext | None] = (
    contextvars.ContextVar("xsgent_active_privacy_context", default=None)
)


def _merge_counts(dst: dict[str, int], src: Mapping[str, int]) -> None:
    for k, v in src.items():
        dst[k] = dst.get(k, 0) + int(v)


def _redact_string(
    text: str,
    *,
    policy: RedactionPolicySnapshot,
    scope: RedactionScope,
    counts: dict[str, int],
    issued: set[str],
    structured_field_kind: str | None = None,
) -> str:
    if not text:
        return text
    if _RE_DATA_BINARY_URL.search(text):
        raise PrivacyProxyError(
            "Unsupported inline binary/image data URL blocked by privacy proxy",
            code="PRIVACY_UNSUPPORTED",
        )
    try:
        res = redact(
            text,
            policy_snapshot=policy,
            scope=scope,
            structured_field_kind=structured_field_kind,
        )
    except RedactionError as exc:
        raise PrivacyProxyError(str(exc), code=exc.code) from exc
    _merge_counts(counts, res.counts)
    issued.update(res.issued_aliases)
    return res.text


_BINARY_FIELD = frozenset(
    {
        "image_url",
        "input_audio",
        "inline_data",
        "file_data",
        "audio_data",
        "video_data",
        "base64",
        "binary_data",
        "attachment",
        "attachments",
    }
)
_PLACEHOLDER_SECRET = "<REDACTED:secret>"


def _collect_credential_values(value: Any, schema_roots: Sequence[Any] = ()) -> tuple[str, ...]:
    try:
        return collect_credential_values(value, schema_roots)
    except RedactionError as exc:
        raise PrivacyProxyError(str(exc), code=exc.code) from None


def _redact_credential_value(value: Any, counts: dict[str, int]) -> Any:
    """Discard the complete nonempty credential field, including nested/space-containing values."""
    if value is None or value == "" or value == _PLACEHOLDER_SECRET:
        return value
    counts["secret"] = counts.get("secret", 0) + 1
    return _PLACEHOLDER_SECRET


def _assert_safe_control(
    value: Any, *, policy: RedactionPolicySnapshot, scope: RedactionScope
) -> None:
    """Don't silently mutate protocol identities/constraints; block detected private content."""
    if isinstance(value, str):
        result = _redact_string(value, policy=policy, scope=scope, counts={}, issued=set())
        if result != value:
            raise PrivacyProxyError(
                "Sensitive data in a protocol control or schema constraint",
                code="PRIVACY_UNSUPPORTED",
            )
    elif isinstance(value, list):
        for item in value:
            _assert_safe_control(item, policy=policy, scope=scope)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _assert_safe_control(key, policy=policy, scope=scope)
            _assert_safe_control(item, policy=policy, scope=scope)


def _redact_json_values(
    obj: Any,
    *,
    policy: RedactionPolicySnapshot,
    scope: RedactionScope,
    counts: dict[str, int],
    issued: set[str],
) -> Any:
    """Recursively redact data values with field context, not a key-blind string walk."""
    if isinstance(obj, str):
        # Tool results/parameters sometimes contain JSON serialized as a string.
        if obj.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(obj)
            except (json.JSONDecodeError, RecursionError):
                pass
            else:
                if isinstance(parsed, dict | list):
                    transformed = _redact_json_values(
                        parsed, policy=policy, scope=scope, counts=counts, issued=issued
                    )
                    return (
                        obj
                        if transformed == parsed
                        else json.dumps(transformed, ensure_ascii=False)
                    )
        return _redact_string(obj, policy=policy, scope=scope, counts=counts, issued=issued)
    if isinstance(obj, list):
        return [
            _redact_json_values(v, policy=policy, scope=scope, counts=counts, issued=issued)
            for v in obj
        ]
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if not isinstance(k, str):
                raise PrivacyProxyError("Unsupported non-string field", code="PRIVACY_UNSUPPORTED")
            _assert_safe_control(k, policy=policy, scope=scope)
            if normalize_field_name(k) in _BINARY_FIELD and v is not None:
                raise PrivacyProxyError("Unsupported binary field", code="PRIVACY_UNSUPPORTED")
            out[k] = (
                _redact_credential_value(v, counts)
                if is_sensitive_field(k)
                else _redact_json_values(
                    v, policy=policy, scope=scope, counts=counts, issued=issued
                )
            )
        return out
    return obj


def _redact_content_part(
    part: Any,
    *,
    policy: RedactionPolicySnapshot,
    scope: RedactionScope,
    counts: dict[str, int],
    issued: set[str],
) -> Any:
    if isinstance(part, str):
        return _redact_json_values(part, policy=policy, scope=scope, counts=counts, issued=issued)
    if not isinstance(part, Mapping) or part.get("type") not in {
        "text",
        "input_text",
        "output_text",
    }:
        raise PrivacyProxyError(
            "Unsupported non-text content part blocked by privacy proxy",
            code="PRIVACY_UNSUPPORTED",
        )
    if set(part) - {"type", "text"} or not isinstance(part.get("text"), str):
        raise PrivacyProxyError("Unsupported text part fields", code="PRIVACY_UNSUPPORTED")
    return {
        "type": part["type"],
        "text": _redact_json_values(
            part["text"], policy=policy, scope=scope, counts=counts, issued=issued
        ),
    }


def _redact_message(
    msg: Mapping[str, Any],
    *,
    policy: RedactionPolicySnapshot,
    scope: RedactionScope,
    counts: dict[str, int],
    issued: set[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in msg.items():
        if k in _PROTECTED_MESSAGE_KEYS:
            # Canonical input is not authenticated provider state; never let opaque
            # fields smuggle arbitrary nested data.
            if (
                k in {"signature", "thought_signature", "reasoning_signature", "encrypted_content"}
                and not isinstance(v, str)
                and v is not None
            ):
                raise PrivacyProxyError(
                    "Unsupported opaque message field", code="PRIVACY_UNSUPPORTED"
                )
            _assert_safe_control(v, policy=policy, scope=scope)
            out[k] = v
            continue
        if k == "content":
            if isinstance(v, str):
                out[k] = _redact_json_values(
                    v, policy=policy, scope=scope, counts=counts, issued=issued
                )
            elif isinstance(v, list):
                out[k] = [
                    _redact_content_part(
                        p, policy=policy, scope=scope, counts=counts, issued=issued
                    )
                    for p in v
                ]
            elif v is None:
                out[k] = v
            else:
                raise PrivacyProxyError("Unsupported message content", code="PRIVACY_UNSUPPORTED")
            continue
        if k in {"reasoning_content", "refusal"} and (isinstance(v, str) or v is None):
            out[k] = _redact_json_values(
                v, policy=policy, scope=scope, counts=counts, issued=issued
            )
            continue
        if k == "tool_calls" and isinstance(v, list):
            red_calls: list[Any] = []
            for tc in v:
                if not isinstance(tc, Mapping) or set(tc) - {"id", "type", "function"}:
                    raise PrivacyProxyError("Unsupported tool call", code="PRIVACY_UNSUPPORTED")
                fn = tc.get("function")
                if not isinstance(fn, Mapping) or set(fn) - {"name", "arguments"}:
                    raise PrivacyProxyError("Unsupported function call", code="PRIVACY_UNSUPPORTED")
                tc_copy = dict(tc)
                for control in ("id", "type"):
                    _assert_safe_control(tc.get(control), policy=policy, scope=scope)
                _assert_safe_control(fn.get("name"), policy=policy, scope=scope)
                fn_copy = dict(fn)
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str) and raw_args.strip():
                    try:
                        parsed = json.loads(raw_args)
                    except json.JSONDecodeError as exc:
                        raise PrivacyProxyError(
                            "Invalid structured tool argument history",
                            code="PRIVACY_UNSUPPORTED",
                        ) from exc
                    if not isinstance(parsed, dict):
                        raise PrivacyProxyError(
                            "Unsupported tool argument shape", code="PRIVACY_UNSUPPORTED"
                        )
                    red_parsed = _redact_json_values(
                        parsed, policy=policy, scope=scope, counts=counts, issued=issued
                    )
                    fn_copy["arguments"] = json.dumps(red_parsed, ensure_ascii=False)
                elif raw_args not in ("", None):
                    raise PrivacyProxyError(
                        "Unsupported tool argument history", code="PRIVACY_UNSUPPORTED"
                    )
                tc_copy["function"] = fn_copy
                red_calls.append(tc_copy)
            out[k] = red_calls
            continue
        # No raw passthrough for unknown message keys, e.g. proprietary file attachments.
        if v is not None:
            raise PrivacyProxyError("Unsupported message field", code="PRIVACY_UNSUPPORTED")
        out[k] = v
    return out


def _redact_schema(
    node: Any,
    *,
    policy: RedactionPolicySnapshot,
    scope: RedactionScope,
    counts: dict[str, int],
    issued: set[str],
    credential_field: bool = False,
) -> Any:
    """Preserve schema structure; mask annotation examples, reject sensitive constraints."""
    if not isinstance(node, Mapping):
        return node
    res: dict[str, Any] = {}
    for k, v in node.items():
        if k in {"description", "title", "$comment", "example", "examples", "default"}:
            if credential_field and k in {"example", "examples", "default"}:
                res[k] = _redact_credential_value(v, counts)
            else:
                res[k] = _redact_json_values(
                    v, policy=policy, scope=scope, counts=counts, issued=issued
                )
        elif k in {
            "properties",
            "$defs",
            "definitions",
            "patternProperties",
            "dependentSchemas",
        } and isinstance(v, Mapping):
            children = {}
            for pk, pv in v.items():
                _assert_safe_control(pk, policy=policy, scope=scope)
                children[pk] = _redact_schema(
                    pv,
                    policy=policy,
                    scope=scope,
                    counts=counts,
                    issued=issued,
                    credential_field=is_sensitive_field(pk),
                )
            res[k] = children
        elif k in {
            "items",
            "additionalProperties",
            "not",
            "if",
            "then",
            "else",
            "contains",
            "propertyNames",
        } and isinstance(v, Mapping):
            res[k] = _redact_schema(
                v,
                policy=policy,
                scope=scope,
                counts=counts,
                issued=issued,
                credential_field=credential_field,
            )
        elif k in {"anyOf", "oneOf", "allOf", "prefixItems", "items"} and isinstance(v, list):
            res[k] = [
                _redact_schema(
                    sub,
                    policy=policy,
                    scope=scope,
                    counts=counts,
                    issued=issued,
                    credential_field=credential_field,
                )
                for sub in v
            ]
        else:
            if credential_field and k in {"enum", "const"}:
                raise PrivacyProxyError(
                    "Credential in schema constraint", code="PRIVACY_UNSUPPORTED"
                )
            _assert_safe_control(v, policy=policy, scope=scope)
            res[k] = v
    return res


def _redact_tool_schema(
    tool: Mapping[str, Any],
    *,
    policy: RedactionPolicySnapshot,
    scope: RedactionScope,
    counts: dict[str, int],
    issued: set[str],
) -> dict[str, Any]:
    if tool.get("type") != "function" or set(tool) - {"type", "function"}:
        raise PrivacyProxyError("Unsupported tool schema", code="PRIVACY_UNSUPPORTED")
    fn = tool.get("function")
    if not isinstance(fn, Mapping):
        raise PrivacyProxyError("Unsupported function schema", code="PRIVACY_UNSUPPORTED")
    out_fn: dict[str, Any] = {}
    for k, v in fn.items():
        if k == "parameters":
            out_fn[k] = _redact_schema(v, policy=policy, scope=scope, counts=counts, issued=issued)
        elif k == "description":
            out_fn[k] = _redact_json_values(
                v, policy=policy, scope=scope, counts=counts, issued=issued
            )
        else:
            _assert_safe_control(v, policy=policy, scope=scope)
            out_fn[k] = v
    return {"type": "function", "function": out_fn}


def _redact_response_format(
    value: Mapping[str, Any] | None,
    *,
    policy: RedactionPolicySnapshot,
    scope: RedactionScope,
    counts: dict[str, int],
    issued: set[str],
) -> dict[str, Any] | None:
    if value is None:
        return None
    kind = value.get("type")
    if kind == "json_schema" and isinstance(value.get("json_schema"), Mapping):
        schema = {}
        for k, v in value["json_schema"].items():
            if k == "schema":
                schema[k] = _redact_schema(
                    v, policy=policy, scope=scope, counts=counts, issued=issued
                )
            elif k == "description":
                schema[k] = _redact_json_values(
                    v, policy=policy, scope=scope, counts=counts, issued=issued
                )
            else:
                _assert_safe_control(v, policy=policy, scope=scope)
                schema[k] = v
        if set(value) - {"type", "json_schema"}:
            raise PrivacyProxyError(
                "Unsupported response format fields", code="PRIVACY_UNSUPPORTED"
            )
        return {"type": kind, "json_schema": schema}
    if kind in {"text", "json_object"} and set(value) == {"type"}:
        return dict(value)
    raise PrivacyProxyError("Unsupported response format", code="PRIVACY_UNSUPPORTED")


def _identity_secret_values(scope: PrivacyScope) -> tuple[str, ...]:
    if scope.identity is None:
        return ()
    key = scope.identity.key
    b64 = base64.b64encode(key).decode("ascii")
    urlsafe = base64.urlsafe_b64encode(key).decode("ascii")
    return tuple(
        sorted({b64, b64.rstrip("="), urlsafe, urlsafe.rstrip("="), key.hex(), key.hex().upper()})
    )


def transform_outbound_request(
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None,
    *,
    policy: PrivacyPolicySnapshot,
    scope: PrivacyScope,
    request_id: str | None = None,
    attempt_id: str | None = None,
    call_site: str = "main_turn",
    provider: str = "",
    protocol: str = "chat_completions",
    response_format: Mapping[str, Any] | None = None,
    session_id: str = "",
) -> RequestView:
    """在出站请求发送前脱敏所有消息与工具描述，返回不可变 RequestView 与安全遥测事件。"""
    req_id = request_id or f"req_{uuid.uuid4().hex[:12]}"
    att_id = attempt_id or f"att_{uuid.uuid4().hex[:12]}"
    if protocol not in {
        "openai-chat",
        "chat_completions",
        "openai-responses",
        "anthropic",
        "gemini",
    }:
        raise PrivacyProxyError("Unsupported model protocol", code="PRIVACY_UNSUPPORTED")
    started = time.monotonic()
    red_policy = replace(
        policy.to_redaction_policy(),
        secret_values=tuple(
            sorted(
                set(
                    _collect_credential_values(list(messages), [list(tools or ()), response_format])
                )
                | set(_identity_secret_values(scope))
            )
        ),
    )
    engine_scope = scope.engine_scope
    gen = scope.generation

    counts: dict[str, int] = {}
    issued: set[str] = set()

    # Replayed model-authored history may retain aliases from an earlier accepted
    # request, especially after context compaction. Only this receiver's confirmed
    # tokens can be granted again, and never a newly identified credential.
    confirmed = scope.confirmed_aliases(gen)

    def filter_history(value: Any) -> Any:
        if isinstance(value, str):

            def replace_alias(match: re.Match[str]) -> str:
                alias = match.group(0)
                if alias not in confirmed:
                    return "<REDACTED:alias>"
                raw = scope.resolve_alias(alias, expected_generation=gen, issued_aliases=confirmed)
                if raw is None or any(
                    secret and secret in raw for secret in red_policy.secret_values
                ):
                    return "<REDACTED:alias>"
                issued.add(alias)
                return alias

            return _RE_EXACT_ALIAS.sub(replace_alias, value)
        if isinstance(value, list):
            return [filter_history(item) for item in value]
        if isinstance(value, Mapping):
            return {k: filter_history(v) for k, v in value.items()}
        return value

    # Layer A 缓存环境指纹：覆盖完整策略、known_secrets、key_generation、principal、schema_revision
    # 绝不绑定 receiver/provider/model/protocol，以便切换模型时复用安全脱敏段
    policy_fingerprint_payload = json.dumps(
        {
            "profile": red_policy.profile,
            "mask_secrets": red_policy.mask_secrets,
            "mask_project_titles": red_policy.mask_project_titles,
            "mask_paths": red_policy.mask_paths,
            "mask_hosts": red_policy.mask_hosts,
            "mask_ips": red_policy.mask_ips,
            "mask_private_ipv4": red_policy.mask_private_ipv4,
            "mask_private_ipv6": red_policy.mask_private_ipv6,
            "mask_link_local": red_policy.mask_link_local,
            "mask_cgnat": red_policy.mask_cgnat,
            "mask_macs": red_policy.mask_macs,
            "mask_ssh_identities": red_policy.mask_ssh_identities,
            "mask_labeled_pii": red_policy.mask_labeled_pii,
            "preserve_url_structure": red_policy.preserve_url_structure,
            "mask_users": red_policy.mask_users,
            "mask_emails": red_policy.mask_emails,
            "mask_urls": red_policy.mask_urls,
            "mask_custom_terms": red_policy.mask_custom_terms,
            "expand_custom_fqdn": red_policy.expand_custom_fqdn,
            "workspaces": red_policy.workspaces,
            "project_titles": red_policy.project_titles,
            "home_dir": red_policy.home_dir,
            "custom_terms": [
                (r.term, r.case_sensitive, r.word_boundary, r.enabled)
                for r in red_policy.custom_terms
            ],
            "custom_regexes": [
                (r.pattern.pattern, r.pattern.flags, r.kind, r.reversible)
                for r in red_policy.custom_regexes
            ],
            "public_doc_hosts": sorted(red_policy.public_doc_hosts),
            "max_text_bytes": red_policy.max_text_bytes,
            "max_scan_ms": red_policy.max_scan_ms,
            "revision": red_policy.revision,
            "schema_revision": _SEGMENT_CACHE_SCHEMA_REVISION,
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    policy_digest = hashlib.sha256(policy_fingerprint_payload).digest()
    secrets_payload = json.dumps(red_policy.secret_values, ensure_ascii=False).encode("utf-8")
    secrets_fp = hmac.digest(scope._root_key, b"known-secrets:" + secrets_payload, "sha256")
    principal_tag = (
        scope._identity.principal_hash.encode("ascii")
        if scope._identity is not None
        else scope.scope_id.encode("utf-8")
    )
    env_fp = hmac.digest(
        scope._root_key,
        policy_digest + secrets_fp + str(gen).encode("ascii") + b":" + principal_tag,
        "sha256",
    )
    cache_hits = 0
    cache_misses = 0
    cache_invalidations = scope._segment_cache.check_env_fingerprint(env_fp)

    def _hydrate_cached_aliases(entry: _CachedSegment) -> None:
        for cat, raw_val, canon_val in entry.alias_entries:
            engine_scope.alias_for(
                cat,
                raw_val,
                canonical_value=canon_val,
                free_text=True,
                reversible=True,
            )

    def _capture_alias_entries(aliases: AbstractSet[str]) -> tuple[tuple[str, str, str], ...]:
        captured: list[tuple[str, str, str]] = []
        with engine_scope._lock:
            for al in sorted(aliases):
                rev = engine_scope._reverse.get(al)
                if rev is not None:
                    cat, raw_val = rev
                    canon = engine_scope._reverse_canonical.get(al, raw_val)
                    captured.append((cat, raw_val, canon))
        return tuple(captured)

    def _segment_key(kind: str, obj: Any) -> bytes | None:
        try:
            raw_bytes = json.dumps(
                obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        except (TypeError, ValueError):
            return None
        content_digest = hashlib.sha256(raw_bytes).digest()
        return hmac.digest(
            scope._root_key, kind.encode("ascii") + b":" + env_fp + content_digest, "sha256"
        )

    red_messages = []
    for message in messages:
        is_assistant = message.get("role") == "assistant"
        if is_assistant:
            # Assistant 历史受当前接收方 confirmed_aliases 约束，不走跨接收方 Layer A 缓存
            filtered_msg = {
                k: filter_history(v) if k in {"content", "tool_calls", "reasoning_content"} else v
                for k, v in message.items()
            }
            red_messages.append(
                _redact_message(
                    filtered_msg,
                    policy=red_policy,
                    scope=engine_scope,
                    counts=counts,
                    issued=issued,
                )
            )
            cache_misses += 1
            continue
        seg_key = _segment_key("msg", message)
        cached = scope._segment_cache.get(seg_key) if seg_key is not None else None
        if cached is not None:
            cache_hits += 1
            _hydrate_cached_aliases(cached)
            _merge_counts(counts, dict(cached.counts))
            issued.update(cached.issued_aliases)
            red_messages.append(json.loads(json.dumps(cached.value, ensure_ascii=False)))
        else:
            cache_misses += 1
            seg_counts: dict[str, int] = {}
            seg_issued: set[str] = set()
            red_msg = _redact_message(
                message, policy=red_policy, scope=engine_scope, counts=seg_counts, issued=seg_issued
            )
            _merge_counts(counts, seg_counts)
            issued.update(seg_issued)
            if seg_key is not None:
                scope._segment_cache.put(
                    seg_key,
                    _CachedSegment(
                        value=json.loads(json.dumps(red_msg, ensure_ascii=False)),
                        counts=tuple(sorted(seg_counts.items())),
                        issued_aliases=frozenset(seg_issued),
                        alias_entries=_capture_alias_entries(seg_issued),
                    ),
                )
            red_messages.append(red_msg)

    red_tools: list[dict[str, Any]] | None = None
    if tools is not None:
        red_tools = []
        for t in tools:
            seg_key = _segment_key("tool", t)
            cached = scope._segment_cache.get(seg_key) if seg_key is not None else None
            if cached is not None:
                cache_hits += 1
                _hydrate_cached_aliases(cached)
                _merge_counts(counts, dict(cached.counts))
                issued.update(cached.issued_aliases)
                red_tools.append(json.loads(json.dumps(cached.value, ensure_ascii=False)))
            else:
                cache_misses += 1
                seg_counts = {}
                seg_issued = set()
                red_tool = _redact_tool_schema(
                    t, policy=red_policy, scope=engine_scope, counts=seg_counts, issued=seg_issued
                )
                _merge_counts(counts, seg_counts)
                issued.update(seg_issued)
                if seg_key is not None:
                    scope._segment_cache.put(
                        seg_key,
                        _CachedSegment(
                            value=json.loads(json.dumps(red_tool, ensure_ascii=False)),
                            counts=tuple(sorted(seg_counts.items())),
                            issued_aliases=frozenset(seg_issued),
                            alias_entries=_capture_alias_entries(seg_issued),
                        ),
                    )
                red_tools.append(red_tool)

    red_format = _redact_response_format(
        response_format, policy=red_policy, scope=engine_scope, counts=counts, issued=issued
    )
    total_hits = sum(counts.values())
    secret_hits = sum(
        v
        for k, v in counts.items()
        if canonical_redaction_category(k) in SECRET_REDACTION_CATEGORIES
    )
    project_hits = counts.get("project", 0)

    # 仅保留聚合后的类别计数，严禁任何原文或秘密去重数
    safe_counts = dict(counts)
    now = time.time()
    checked_event = {
        "type": "privacy/request_checked",
        "request_id": req_id,
        "attempt_id": att_id,
        "call_site": call_site,
        "session_id": session_id,
        "provider": provider,
        "protocol": protocol,
        "scope_generation": gen,
        "counts": safe_counts,
        "total_hits": total_hits,
        "secret_hits": secret_hits,
        "project_hits": project_hits,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "cache_invalidations": cache_invalidations,
        "processing_ms": round((time.monotonic() - started) * 1000, 3),
        "outcome": "checked",
        "timestamp": now,
    }
    return RequestView(
        request_id=req_id,
        attempt_id=att_id,
        call_site=call_site,
        provider=provider,
        protocol=protocol,
        scope_generation=gen,
        redacted_messages=red_messages,
        redacted_tools=red_tools,
        counts=safe_counts,
        total_hits=total_hits,
        secret_hits=secret_hits,
        project_hits=project_hits,
        issued_aliases=frozenset(issued),
        safe_events=(checked_event,),
        redacted_response_format=red_format,
    )


def aliases_in_wire(body: Any, issued_aliases: AbstractSet[str]) -> frozenset[str]:
    """Only aliases present in the accepted wire request may be resolved in its reply."""
    serialized = json.dumps(body, ensure_ascii=False)
    return frozenset(m.group(0) for m in _RE_EXACT_ALIAS.finditer(serialized)) & issued_aliases


def guard_protocol_body(
    body: Mapping[str, Any],
    policy: PrivacyPolicySnapshot,
    scope: PrivacyScope,
) -> None:
    """Check adapter-inserted opaque thinking blocks and reject binary during privacy mode.

    The adapters construct all ordinary content from the already transformed canonical
    messages/schemas. The signed thinking replay is the one exception: it cannot be
    modified without corrupting its signature, so reject detected sensitive values.
    """
    master_secrets = _identity_secret_values(scope)
    red_policy = replace(policy.to_redaction_policy(), secret_values=master_secrets)

    def walk(value: Any, *, content: bool = False) -> None:
        if isinstance(value, str):
            if any(secret in value for secret in master_secrets):
                raise PrivacyProxyError(
                    "Sensitive identity material in wire body", code="PRIVACY_UNSUPPORTED"
                )
        elif isinstance(value, Mapping):
            for field_name in value:
                walk(field_name)
            kind = value.get("type")
            if (
                content
                and isinstance(kind, str)
                and kind
                in {
                    "image",
                    "input_image",
                    "audio",
                    "file",
                    "document",
                }
            ):
                raise PrivacyProxyError("Unsupported protocol binary", code="PRIVACY_UNSUPPORTED")
            if content and ("inlineData" in value or "image_url" in value):
                raise PrivacyProxyError("Unsupported protocol binary", code="PRIVACY_UNSUPPORTED")
            if content and value.get("type") == "thinking":
                thought = value.get("thinking")
                _assert_safe_control(thought, policy=red_policy, scope=scope.engine_scope)
            for key, child in value.items():
                walk(
                    child,
                    content=content or (value is body and key in ("messages", "input", "contents")),
                )
        elif isinstance(value, list):
            for child in value:
                walk(child, content=content)

    # All body fields can carry identity material, including provider-specific
    # extensions outside messages. Binary / thinking validation remains intact.
    walk(body)


class StreamRehydrator:
    """语法受限的流式展示还原器（设计 0047 §4.6 / R28）。

    - 仅在遇到可能的 ``{{...}}`` 或 ``Project_`` 前缀时暂存最多 36 字符；
    - 仅还原当前 ``PrivacyScope`` 已签发的合法别名；
    - L1 ``<REDACTED:...>`` 与未知别名原样透传，绝不错误拼接或阻塞正常文本。
    """

    def __init__(
        self,
        scope: PrivacyScope,
        *,
        expected_generation: int | None = None,
        issued_aliases: AbstractSet[str] | None = None,
        protect_structured: bool = False,
    ) -> None:
        self._scope = scope
        self._issued_aliases = issued_aliases
        self._expected_generation = expected_generation
        self._buf: str = ""
        self._previous_char = ""
        self._prefix: str = ""
        self._structured_mode: bool | None = None if protect_structured else False

    def _replace_complete(self, text: str) -> str:
        def _sub(match: re.Match[str]) -> str:
            token = match.group(0)
            if (
                token.startswith("Project_")
                and match.start() == 0
                and re.fullmatch(r"[A-Za-z0-9_]", self._previous_char)
            ):
                return token
            resolved = self._scope.resolve_alias(
                token,
                expected_generation=self._expected_generation,
                issued_aliases=self._issued_aliases,
            )
            if resolved is None:
                return token
            return resolved

        result = _RE_EXACT_ALIAS.sub(_sub, text)
        if text:
            self._previous_char = text[-1]
        return result

    def _classify_initial_text(self, chunk: str) -> str:
        """Keep implicit JSON objects/arrays and named JSON fences opaque.

        Ordinary Markdown code fences are display text, not an output protocol.
        Wait only for a bounded initial fence info string to distinguish JSON.
        Explicit structured output is handled by the caller, not this heuristic.
        """
        self._prefix += chunk
        # Classify using the same bounded window whether a provider sends one
        # large delta or several smaller ones.
        prefix = self._prefix[:65].lstrip()
        if not prefix:
            if len(self._prefix) <= 64:
                return ""
            self._structured_mode = True
        elif prefix.startswith("{"):
            if len(prefix) == 1 and len(self._prefix) <= 64:
                return ""
            self._structured_mode = not prefix.startswith("{{")
        elif prefix.startswith("["):
            tail = prefix[1:].lstrip()
            if not tail and len(self._prefix) <= 64:
                return ""
            self._structured_mode = not tail or tail[0] in '{["]-0123456789tfn'
        elif prefix.startswith(("`", "~")):
            # CommonMark fences may use more than three matching markers. The
            # info string must name JSON/JSONC exactly, not e.g. jsonnet.
            marker = prefix[0]
            rest = prefix.lstrip(marker)
            fence_len = len(prefix) - len(rest)
            info = rest.lstrip(" \t")
            pending = not rest or (
                fence_len >= 3 and any(lang.startswith(info.lower()) for lang in ("json", "jsonc"))
            )
            if pending and len(self._prefix) <= 64:
                return ""
            self._structured_mode = fence_len >= 3 and (
                pending or bool(re.match(r"(?i)jsonc?(?=\s)", info))
            )
        else:
            self._structured_mode = False
        ready, self._prefix = self._prefix, ""
        return ready

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        if self._structured_mode is None:
            chunk = self._classify_initial_text(chunk)
            if not chunk:
                return ""
        if self._structured_mode:
            return chunk
        data = self._buf + chunk
        self._buf = ""

        # 查找尾部可能未闭合的 "{{" 或 "Project_" 前缀
        hold_from = len(data)
        tail_start = max(0, len(data) - _MAX_ALIAS_LEN)
        tail = data[tail_start:]

        # 检查尾部是否以 "{"、"{{" 或未闭合的 "{{..." 结尾
        brace_idx = tail.rfind("{{")
        if brace_idx != -1 and "}}" not in tail[brace_idx:]:
            hold_from = min(hold_from, tail_start + brace_idx)
        elif data.endswith("{"):
            hold_from = min(hold_from, len(data) - 1)

        # 检查尾部是否以未完整的 "Project_" 别名结尾（总长 20 = 8 + 12）
        proj_idx = tail.rfind("Project_")
        if proj_idx != -1:
            rem = tail[proj_idx:]
            if len(rem) <= 20 and re.fullmatch(r"Project_[a-z2-7]*", rem):
                hold_from = min(hold_from, tail_start + proj_idx)
        else:
            for prefix in ("Project", "Projec", "Proje", "Proj", "Pro", "Pr", "P"):
                if data.endswith(prefix):
                    hold_from = min(hold_from, len(data) - len(prefix))
                    break

        emit_part = data[:hold_from]
        self._buf = data[hold_from:]
        return self._replace_complete(emit_part)

    def flush(self) -> str:
        if self._prefix:
            prefix, self._prefix = self._prefix, ""
            return prefix
        if not self._buf:
            return ""
        rem = self._buf
        self._buf = ""
        return self._replace_complete(rem)
