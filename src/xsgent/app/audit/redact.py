"""审计导出分级脱敏、规则管理与干跑预审（设计 0010 §8.1 / 设计 0044 §44-A）。

核心安全契约：
- L1（凭据与密钥）：``standard`` 与 ``strict`` 均强制开启，绝不输出等价编号占位符；
- L2（基础设施与网络）：IPv4（保留回环/0.0.0.0/RFC 5737）、SSH 目标、主机名、内网域名、邮箱；
- L3（本地身份与路径）：工作区路径、用户主目录、OS 用户名路径段；
- L4（自定义关键词与受限遗留正则）：``standard`` 与 ``strict`` **均生效**，按最长词优先匹配；
- Fail-closed：``audit_redact.toml`` 语法错误或危险正则直接抛 ``RedactConfigError``；
- 同包一致化：通过 ``RedactionSession`` 生成临时顺序别名（``HOST_001``/``WS_001``），不用无盐哈希；
- 动态键脱敏与匿名位置：``redact_obj`` 同时脱敏 key/value，``locations`` 绝不回显明文；
- ``stats_only`` 白名单投影：仅输出允许的聚合统计字段，而非对原始全文做字符串替换。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import tempfile
import tomllib
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.output_filter import redact as base_redact
from xsgent.agent.storage.locks import hold_io_lock
from xsgent.config import xsgent_home

RedactProfile = Literal["standard", "strict", "none"]

MAX_REGEX_LENGTH = 256
MAX_CUSTOM_PATTERNS = 100
MAX_CUSTOM_KEYWORDS = 500
MAX_KEYWORD_LENGTH = 200

DEFAULT_BUILTINS: dict[str, bool] = {
    "secrets": True,
    "ips": True,
    "hosts": True,
    "emails": True,
    "paths": True,
    "usernames": True,
    "identifiers": True,
}


class RedactConfigError(ValueError):
    """脱敏配置文件或规则非法时抛出（Fail-closed，禁止静默降级）。"""


class RedactRevisionConflictError(ValueError):
    """脱敏规则 CAS 保存冲突（409）。"""

    def __init__(self, *, expected_revision: str, current_revision: str) -> None:
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        super().__init__(
            f"脱敏规则已被其他客户端更新（expected={expected_revision}, "
            f"current={current_revision}）"
        )


# ---------- L1: 密钥与凭据（绝不使用等价递增编号） ----------
_RE_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.S,
)
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_RE_SK_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_RE_GITHUB_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
_RE_SLACK_TOKEN = re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")
_RE_GOOGLE_API_KEY = re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")

# ---------- L2/L3: 网络、主机与本地身份 ----------
_RE_PRIVATE_IP = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
)
_RE_WRITER_HOST = re.compile(r"\b(tui|web|cli)@([^:\s\"']+):(\d+)\b")
_RE_SSH_TARGET = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"([A-Za-z_][A-Za-z0-9._-]{0,31})@"
    r"(\d{1,3}(?:\.\d{1,3}){3})"
    r"(?::(\d{1,5}))?"
    r"(?!(?:\.\d|[A-Za-z0-9_]))"
)
_RE_PUBLIC_IPV4 = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(\d{1,3}(?:\.\d{1,3}){3})"
    r"(?!(?:\.\d|[A-Za-z0-9_]))"
)
_RE_INTERNAL_DOMAIN = re.compile(
    r"\b[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
    r"\.(?:internal|local|corp|lan|intranet|home\.arpa)\b",
    re.I,
)
_RE_EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]{1,64})@"
    r"((?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24})"
    r"(?![A-Za-z0-9._%+-])"
)
_RE_UNIX_USER_PATH = re.compile(r"(/(?:Users|home)/)([A-Za-z0-9._-]{1,64})(?=/|$|[\s\"'`,;:])")
_RE_WIN_USER_PATH = re.compile(r"([A-Za-z]:\\Users\\)([A-Za-z0-9._-]{1,64})(?=\\|$|[\s\"'`,;:])")

# standard 档位单独统计命中的敏感模式（用于 dry-run，绝不回显原文）
_COUNT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", _RE_PRIVATE_KEY),
    ("jwt", _RE_JWT),
    ("api_key_sk", _RE_SK_KEY),
    ("github_token", _RE_GITHUB_TOKEN),
    ("slack_token", _RE_SLACK_TOKEN),
    ("google_api_key", _RE_GOOGLE_API_KEY),
    (
        "auth_header",
        re.compile(
            r"(?i)\b(?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token|digest)?\s*(?!\*\*\*)[^\s\"',]+"
        ),
    ),
    ("bearer", re.compile(r"(?i)\bbearer\s+(?!\*\*\*)[A-Za-z0-9._~+/=-]{8,}")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "secret_kv",
        re.compile(
            r"(?i)[\w.-]*(?:password|passwd|passphrase|secret|token|api[_-]?key|apikey|"
            r"access[_-]?key|private[_-]?key|credential|cookie)[\w.-]*\s*[=:]\s*[\"']?"
            r"(?!\d+(?:[\s\"',;&)}\]]|$))(?!\*\*\*)[^\s\"',;&)}\]=]{4,}"
        ),
    ),
    ("url_credential", re.compile(r"\b[a-zA-Z][\w+.-]*://[^\s:/@]+:[^\s@/]+@")),
)

# 不安全正则检测（防止嵌套量词/回溯 ReDoS 与反向引用/环视滥用）
_RE_NESTED_QUANTIFIER = re.compile(r"\([^)]*[+*][^)]*\)\s*[+*{]")
_RE_CONSECUTIVE_QUANTIFIER = re.compile(r"(?<!\\)[+*]\s*[+*]")
_RE_BACKREF = re.compile(r"(?<!\\)\\[1-9]|(?<!\\)\(\?P=")
_RE_LOOKBEHIND = re.compile(r"(?<!\\)\(\?<[=!]")

# 静态结构化安全键名（审计 schema 中的固定字段，无需作为敏感动态键脱敏）
_SAFE_STRUCTURAL_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "exported_at",
        "data_completeness",
        "session",
        "sessions",
        "id",
        "session_id",
        "title",
        "cwd",
        "model",
        "provider",
        "created_at",
        "updated_at",
        "task_archetype",
        "xsgent_version",
        "harness_git_sha",
        "summary",
        "totals",
        "tokens",
        "cost",
        "cost_usd",
        "estimated_cost_usd",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "total_tokens",
        "llm_calls",
        "tool_calls",
        "turns",
        "turn_count",
        "duration_ms",
        "diagnostics",
        "health_score",
        "issues",
        "rules",
        "redaction",
        "profile",
        "hits",
        "by_kind",
        "unredacted",
        "sample_locations",
        "scope",
        "session_count",
        "by_model",
        "by_archetype",
        "by_tool",
        "by_cwd",
        "subagents",
        "tree",
        "messages",
        "message",
        "role",
        "content",
        "type",
        "ts",
        "timestamp",
        "turn_id",
        "tool_call_id",
        "name",
        "status",
        "ok",
        "error",
        "count",
        "ratio",
        "rate",
        "verification",
        "cancellations",
        "context",
        "compaction",
        "economics",
        "rsi",
        "choices",
        "traces",
        "manifest",
        "sha256",
        "files",
        "warnings",
        "mode",
        "content_mode",
        "hierarchy",
        "day",
        "workspace",
        "workspace_alias",
        "session_alias",
        "kind",
        "path",
    }
)


@dataclass
class KeywordRule:
    """单条自定义字面量关键词脱敏规则。"""

    term: str
    id: str = ""
    replacement: str | None = None
    case_sensitive: bool = False
    word_boundary: bool = False
    enabled: bool = True
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "term": self.term,
            "case_sensitive": self.case_sensitive,
            "word_boundary": self.word_boundary,
            "enabled": self.enabled,
        }
        if self.replacement:
            out["replacement"] = self.replacement
        if self.note:
            out["note"] = self.note
        return out


@dataclass
class RedactRulesConfig:
    """``audit_redact.toml`` 的结构化配置（兼容 v1 与 v2）。"""

    schema_version: int = 2
    default_profile: Literal["standard", "strict"] = "strict"
    builtins: dict[str, bool] = field(default_factory=lambda: dict(DEFAULT_BUILTINS))
    keywords: list[KeywordRule] = field(default_factory=list)
    legacy_regex_patterns: list[str] = field(default_factory=list)
    revision: str = "empty"

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "revision": self.revision,
            "default_profile": self.default_profile,
            "builtins": dict(self.builtins),
            "keywords": [kw.to_dict() for kw in self.keywords],
            "legacy_regex_count": len(self.legacy_regex_patterns),
        }


def custom_redact_config_path() -> Path:
    """用户自定义敏感词表路径：``~/.xsgent/audit_redact.toml``。"""
    return xsgent_home() / "audit_redact.toml"


def validate_safe_regex(pattern: str) -> re.Pattern[str]:
    """校验并编译受限正则子集；非法或高回溯风险正则直接抛 ``RedactConfigError``。"""
    if not isinstance(pattern, str) or not pattern.strip():
        raise RedactConfigError("自定义正则不能为空")
    if len(pattern) > MAX_REGEX_LENGTH:
        raise RedactConfigError(f"自定义正则长度超过上限（{MAX_REGEX_LENGTH} 字符）")
    if _RE_NESTED_QUANTIFIER.search(pattern) or _RE_CONSECUTIVE_QUANTIFIER.search(pattern):
        raise RedactConfigError(f"拒绝存在嵌套量词/ReDoS 风险的正则：{pattern[:64]}")
    if _RE_BACKREF.search(pattern):
        raise RedactConfigError(f"拒绝含反向引用的正则：{pattern[:64]}")
    if _RE_LOOKBEHIND.search(pattern):
        raise RedactConfigError(f"拒绝含 lookbehind 的正则：{pattern[:64]}")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise RedactConfigError(f"非法自定义正则（{exc}）：{pattern[:64]}") from exc


def _compute_revision(raw_text: str) -> str:
    return hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:16]


def load_redact_rules_config(
    path: Path | None = None,
    *,
    strict_fail: bool = True,
) -> RedactRulesConfig:
    """加载 ``audit_redact.toml``（兼容 v1 ``terms``/``patterns`` 与 v2 结构化格式）。

    默认 ``strict_fail=True``（Fail-closed）：非法 TOML/字段/正则抛 ``RedactConfigError``。
    """
    target = path if path is not None else custom_redact_config_path()
    if not target.is_file():
        return RedactRulesConfig(revision="empty")
    try:
        raw_text = target.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        if strict_fail:
            raise RedactConfigError(f"无法解析脱敏规则文件 {target.name}：{exc}") from exc
        return RedactRulesConfig(revision="error")

    if not isinstance(data, dict):
        raise RedactConfigError("脱敏规则文件根节点必须是 TOML table")

    revision = _compute_revision(raw_text)
    raw_version = data.get("schema_version", 1)
    schema_version = 2 if raw_version == 2 else 1

    default_profile_raw = str(data.get("default_profile") or "strict").strip().lower()
    if default_profile_raw not in ("standard", "strict"):
        raise RedactConfigError(
            f"非法的 default_profile：{default_profile_raw}（仅允许 standard 或 strict）"
        )
    default_profile: Literal["standard", "strict"] = (
        "standard" if default_profile_raw == "standard" else "strict"
    )

    builtins = dict(DEFAULT_BUILTINS)
    raw_builtins = data.get("builtins")
    if raw_builtins is not None:
        if not isinstance(raw_builtins, dict):
            raise RedactConfigError("builtins 字段必须是 table")
        for k, v in raw_builtins.items():
            if k in builtins:
                builtins[k] = bool(v)
        # L1 密钥脱敏不可关闭
        builtins["secrets"] = True

    keywords: list[KeywordRule] = []
    # v1 terms
    raw_terms = data.get("terms")
    if raw_terms is not None:
        if not isinstance(raw_terms, list):
            raise RedactConfigError("terms 字段必须是字符串数组")
        for idx, item in enumerate(raw_terms, 1):
            if not isinstance(item, str) or not item.strip():
                raise RedactConfigError(f"terms[{idx - 1}] 必须是非空字符串")
            term = item.strip()
            if len(term) > MAX_KEYWORD_LENGTH:
                raise RedactConfigError(f"关键词长度超过上限（{MAX_KEYWORD_LENGTH}）")
            keywords.append(KeywordRule(id=f"term_{idx}", term=term))

    # v2 keywords
    raw_keywords = data.get("keywords")
    if raw_keywords is not None:
        if not isinstance(raw_keywords, list):
            raise RedactConfigError("keywords 字段必须是数组")
        for idx, item in enumerate(raw_keywords, 1):
            if isinstance(item, str):
                term = item.strip()
                if not term:
                    raise RedactConfigError(f"keywords[{idx - 1}] 不能为空")
                keywords.append(KeywordRule(id=f"kw_{idx}", term=term))
            elif isinstance(item, dict):
                term = str(item.get("term") or "").strip()
                if not term:
                    raise RedactConfigError(f"keywords[{idx - 1}].term 不能为空")
                if len(term) > MAX_KEYWORD_LENGTH:
                    raise RedactConfigError(f"关键词长度超过上限（{MAX_KEYWORD_LENGTH}）")
                rep = item.get("replacement")
                rep_str = str(rep).strip() if isinstance(rep, str) and rep.strip() else None
                keywords.append(
                    KeywordRule(
                        id=str(item.get("id") or f"kw_{idx}").strip(),
                        term=term,
                        replacement=rep_str,
                        case_sensitive=bool(item.get("case_sensitive", False)),
                        word_boundary=bool(item.get("word_boundary", False)),
                        enabled=bool(item.get("enabled", True)),
                        note=str(item.get("note") or "").strip(),
                    )
                )
            else:
                raise RedactConfigError(f"keywords[{idx - 1}] 必须是字符串或 table")

    if len(keywords) > MAX_CUSTOM_KEYWORDS:
        raise RedactConfigError(f"自定义关键词数量超过上限（{MAX_CUSTOM_KEYWORDS}）")

    # v1 patterns / v2 legacy_regex_patterns
    legacy_patterns: list[str] = []
    for key in ("patterns", "legacy_regex_patterns"):
        raw_pats = data.get(key)
        if raw_pats is None:
            continue
        if not isinstance(raw_pats, list):
            raise RedactConfigError(f"{key} 字段必须是字符串数组")
        for pat in raw_pats:
            if not isinstance(pat, str) or not pat.strip():
                raise RedactConfigError(f"{key} 中的正则必须是非空字符串")
            validate_safe_regex(pat)
            legacy_patterns.append(pat)

    if len(legacy_patterns) > MAX_CUSTOM_PATTERNS:
        raise RedactConfigError(f"自定义正则数量超过上限（{MAX_CUSTOM_PATTERNS}）")

    return RedactRulesConfig(
        schema_version=schema_version,
        default_profile=default_profile,
        builtins=builtins,
        keywords=keywords,
        legacy_regex_patterns=legacy_patterns,
        revision=revision,
    )


def _toml_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def serialize_redact_rules_toml(config: RedactRulesConfig) -> str:
    """将 ``RedactRulesConfig`` 序列化为规范 v2 TOML。"""
    lines = [
        "schema_version = 2",
        f"default_profile = {_toml_quote(config.default_profile)}",
        "",
        "[builtins]",
    ]
    for key in sorted(DEFAULT_BUILTINS):
        val = True if key == "secrets" else bool(config.builtins.get(key, True))
        lines.append(f"{key} = {'true' if val else 'false'}")

    if config.legacy_regex_patterns:
        lines.append("")
        pats = ", ".join(_toml_quote(p) for p in config.legacy_regex_patterns)
        lines.append(f"legacy_regex_patterns = [{pats}]")

    for kw in config.keywords:
        lines.append("")
        lines.append("[[keywords]]")
        if kw.id:
            lines.append(f"id = {_toml_quote(kw.id)}")
        lines.append(f"term = {_toml_quote(kw.term)}")
        if kw.replacement:
            lines.append(f"replacement = {_toml_quote(kw.replacement)}")
        lines.append(f"case_sensitive = {'true' if kw.case_sensitive else 'false'}")
        lines.append(f"word_boundary = {'true' if kw.word_boundary else 'false'}")
        lines.append(f"enabled = {'true' if kw.enabled else 'false'}")
        if kw.note:
            lines.append(f"note = {_toml_quote(kw.note)}")

    return "\n".join(lines) + "\n"


def save_redact_rules_config(
    config: RedactRulesConfig,
    path: Path | None = None,
    *,
    expected_revision: str | None = None,
    preserve_legacy_regex: bool = True,
) -> RedactRulesConfig:
    """在 ``hold_io_lock`` 与 CAS 保护下原子保存 ``audit_redact.toml``（权限 0600）。"""
    if len(config.keywords) > MAX_CUSTOM_KEYWORDS:
        raise RedactConfigError(f"自定义关键词数量超过上限（{MAX_CUSTOM_KEYWORDS}）")
    for kw in config.keywords:
        if not kw.term.strip():
            raise RedactConfigError("关键词 term 不能为空")
        if len(kw.term.strip()) > MAX_KEYWORD_LENGTH:
            raise RedactConfigError(f"关键词长度超过上限（{MAX_KEYWORD_LENGTH}）")
    for pat in config.legacy_regex_patterns:
        validate_safe_regex(pat)

    target = path if path is not None else custom_redact_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f".{target.name}.lock")

    with hold_io_lock(lock_path, exclusive=True, blocking=True):
        existing = load_redact_rules_config(target, strict_fail=True)
        if expected_revision is not None and existing.revision != expected_revision:
            raise RedactRevisionConflictError(
                expected_revision=expected_revision,
                current_revision=existing.revision,
            )
        to_write = RedactRulesConfig(
            schema_version=2,
            default_profile=config.default_profile,
            builtins={**DEFAULT_BUILTINS, **config.builtins, "secrets": True},
            keywords=list(config.keywords),
            legacy_regex_patterns=(
                list(existing.legacy_regex_patterns)
                if preserve_legacy_regex
                else list(config.legacy_regex_patterns)
            ),
        )
        toml_text = serialize_redact_rules_toml(to_write)
        new_rev = _compute_revision(toml_text)

        fd, tmp_name = tempfile.mkstemp(prefix=".audit_redact.", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(toml_text)
                fh.flush()
                os.fsync(fh.fileno())
            with contextlib.suppress(OSError):
                os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target)
            with contextlib.suppress(OSError):
                os.chmod(target, 0o600)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

        to_write.revision = new_rev
        return to_write


@dataclass
class CompiledCustomRule:
    """编译后的自定义脱敏规则。"""

    kind: str
    pattern: re.Pattern[str]
    replacement: str | None = None
    is_keyword: bool = True


def _compile_keyword_pattern(rule: KeywordRule) -> re.Pattern[str]:
    escaped = re.escape(rule.term)
    if rule.word_boundary:
        prefix = r"\b" if re.match(r"^\w", rule.term) else r"(?<!\w)"
        suffix = r"\b" if re.search(r"\w$", rule.term) else r"(?!\w)"
        expr = f"{prefix}{escaped}{suffix}"
    else:
        expr = escaped
    flags = 0 if rule.case_sensitive else re.IGNORECASE
    return re.compile(expr, flags)


def compile_custom_rules(
    config: RedactRulesConfig | None = None,
    *,
    adhoc_keywords: Sequence[str | KeywordRule] = (),
) -> list[CompiledCustomRule]:
    """将配置文件规则与本次导出临时关键词编译为最长词优先规则列表。"""
    kw_rules: list[KeywordRule] = []
    if config is not None:
        kw_rules.extend(k for k in config.keywords if k.enabled and k.term.strip())
    for idx, item in enumerate(adhoc_keywords, 1):
        if isinstance(item, KeywordRule):
            if item.enabled and item.term.strip():
                kw_rules.append(item)
        elif isinstance(item, str) and item.strip():
            term = item.strip()
            if len(term) > MAX_KEYWORD_LENGTH:
                raise RedactConfigError(f"临时关键词长度超过上限（{MAX_KEYWORD_LENGTH}）")
            kw_rules.append(KeywordRule(id=f"adhoc_{idx}", term=term))

    # 最长词优先，避免短词抢先截断长词导致残留泄露
    kw_rules.sort(key=lambda r: len(r.term), reverse=True)

    compiled: list[CompiledCustomRule] = []
    for kw in kw_rules:
        compiled.append(
            CompiledCustomRule(
                kind="custom_term",
                pattern=_compile_keyword_pattern(kw),
                replacement=kw.replacement,
                is_keyword=True,
            )
        )

    if config is not None:
        for raw_pat in config.legacy_regex_patterns:
            compiled.append(
                CompiledCustomRule(
                    kind="custom_pattern",
                    pattern=validate_safe_regex(raw_pat),
                    replacement=None,
                    is_keyword=False,
                )
            )
    return compiled


def load_custom_redact_patterns(
    path: Path | None = None,
) -> list[tuple[str, re.Pattern[str]]]:
    """兼容接口：加载 ``audit_redact.toml`` 中的自定义敏感词/正则（Fail-closed）。"""
    cfg = load_redact_rules_config(path, strict_fail=True)
    return [(r.kind, r.pattern) for r in compile_custom_rules(cfg)]


class RedactionSession:
    """单次导出包内的临时一致化别名会话（不落盘、不使用无盐哈希）。

    为 ``HOST``/``WS``/``SESSION``/``TURN``/``TOOLCALL``/``IP``/``USER``/``EMAIL``/``KW``
    分配同包一致的顺序别名（如 ``WS_001``、``HOST_001``）；密钥与凭据绝不进入此映射。
    """

    def __init__(
        self,
        *,
        profile: RedactProfile = "strict",
        config: RedactRulesConfig | None = None,
        adhoc_keywords: Sequence[str | KeywordRule] = (),
        workspaces: Iterable[str] = (),
        home: str | None = None,
    ) -> None:
        self.profile: RedactProfile = profile
        self.config: RedactRulesConfig = (
            config if config is not None else load_redact_rules_config(strict_fail=True)
        )
        self.compiled_rules: list[CompiledCustomRule] = compile_custom_rules(
            self.config, adhoc_keywords=adhoc_keywords
        )
        self.home: str = home if home is not None else str(Path.home())
        self._maps: dict[str, dict[str, str]] = {}
        self._counters: dict[str, int] = {}
        self._workspaces: list[str] = []
        for ws in workspaces:
            self.register_workspace(ws)

    def register_workspace(self, workspace: str | None) -> str | None:
        if not workspace:
            return None
        norm = workspace.rstrip("/\\")
        if not norm:
            return None
        if norm not in self._workspaces:
            self._workspaces.append(norm)
            self._workspaces.sort(key=len, reverse=True)
        return self.alias("WS", norm)

    @property
    def workspaces(self) -> list[str]:
        return list(self._workspaces)

    def alias(self, category: str, raw_value: str) -> str:
        cat = category.upper()
        key = raw_value.strip()
        bucket = self._maps.setdefault(cat, {})
        if key not in bucket:
            nxt = self._counters.get(cat, 0) + 1
            self._counters[cat] = nxt
            bucket[key] = f"{cat}_{nxt:03d}"
        return bucket[key]

    def alias_tag(self, category: str, raw_value: str) -> str:
        return f"<{self.alias(category, raw_value)}>"

    def sanitize_location(self, path: str | None) -> str | None:
        if not path:
            return None
        # 仅保留结构化段名与数组索引，替换任何可能含路径/敏感词的动态键
        parts = path.split(".")
        safe_parts: list[str] = []
        for part in parts:
            if not part or part == "$":
                safe_parts.append(part)
                continue
            m = re.match(r"^([A-Za-z0-9_]+)((?:\[\d+\])*)$", part)
            if (m and m.group(1) in _SAFE_STRUCTURAL_KEYS) or re.match(r"^\[\d+\]$", part):
                safe_parts.append(part)
            else:
                safe_parts.append(f"<{self.alias('KEY', part)}>")
        return ".".join(safe_parts)


@dataclass
class RedactReport:
    """脱敏/干跑统计结果（绝不含敏感原文）。"""

    profile: RedactProfile
    hits: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)
    locations: list[dict[str, Any]] = field(default_factory=list)
    unredacted: bool = False

    def add(self, kind: str, count: int, location: str | None = None) -> None:
        if count <= 0:
            return
        self.hits += count
        self.by_kind[kind] = self.by_kind.get(kind, 0) + count
        if location and len(self.locations) < 50:
            self.locations.append({"kind": kind, "count": count, "path": location})

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "hits": self.hits,
            "by_kind": dict(Counter(self.by_kind).most_common()),
            "unredacted": self.unredacted,
            "sample_locations": list(self.locations[:20]),
        }


def _parse_ipv4_octets(ip: str) -> tuple[int, int, int, int] | None:
    """校验 IPv4 字符串：恰好 4 段、每段 0–255 且无非法前导零。"""
    parts = ip.split(".")
    if len(parts) != 4:
        return None
    nums: list[int] = []
    for part in parts:
        if not part.isdigit():
            return None
        if len(part) > 1 and part.startswith("0"):
            return None
        val = int(part)
        if val < 0 or val > 255:
            return None
        nums.append(val)
    return (nums[0], nums[1], nums[2], nums[3])


def _is_preserved_ipv4(octets: tuple[int, int, int, int]) -> bool:
    """保留回环、0.0.0.0 与 RFC 5737 文档保留网段，避免误杀示例/本地地址。"""
    a, b, c, d = octets
    if a == 127 or (a, b, c, d) == (0, 0, 0, 0):
        return True
    return (a, b, c) in ((192, 0, 2), (198, 51, 100), (203, 0, 113))


def _is_private_ipv4(octets: tuple[int, int, int, int]) -> bool:
    a, b, _, _ = octets
    return a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)


def _normalize_custom_rules(
    custom_patterns: list[tuple[str, re.Pattern[str]]] | list[CompiledCustomRule] | None,
    session: RedactionSession | None,
) -> list[CompiledCustomRule]:
    if custom_patterns is not None:
        normalized: list[CompiledCustomRule] = []
        for item in custom_patterns:
            if isinstance(item, CompiledCustomRule):
                normalized.append(item)
            else:
                kind, pat = item
                normalized.append(CompiledCustomRule(kind=kind, pattern=pat))
        return normalized
    if session is not None:
        return session.compiled_rules
    cfg = load_redact_rules_config(strict_fail=True)
    return compile_custom_rules(cfg)


def _sanitize_location_standalone(
    location: str | None, session: RedactionSession | None
) -> str | None:
    if not location:
        return None
    if session is not None:
        return session.sanitize_location(location)
    # 独立调用也匿名化未知动态键
    parts = location.split(".")
    safe_parts: list[str] = []
    dyn_idx = 0
    for part in parts:
        if not part or part == "$":
            safe_parts.append(part)
            continue
        m = re.match(r"^([A-Za-z0-9_]+)((?:\[\d+\])*)$", part)
        if (m and m.group(1) in _SAFE_STRUCTURAL_KEYS) or re.match(r"^\[\d+\]$", part):
            safe_parts.append(part)
        else:
            dyn_idx += 1
            safe_parts.append(f"<KEY_{dyn_idx:03d}>")
    return ".".join(safe_parts)


def redact_text(
    text: str,
    *,
    profile: RedactProfile = "standard",
    workspace: str | None = None,
    home: str | None = None,
    custom_patterns: list[tuple[str, re.Pattern[str]]] | list[CompiledCustomRule] | None = None,
    report: RedactReport | None = None,
    location: str | None = None,
    session: RedactionSession | None = None,
) -> str:
    """按档位脱敏一段文本；可选写入 ``report``。"""
    if not text:
        return text
    if profile == "none":
        if report is not None:
            report.unredacted = True
        return text

    safe_loc = _sanitize_location_standalone(location, session)
    out = text

    # ---------- L1: 私钥、JWT、主流 API Token 与凭据（standard/strict 强制开启） ----------
    for kind, pattern in (
        ("private_key", _RE_PRIVATE_KEY),
        ("jwt", _RE_JWT),
        ("api_key_sk", _RE_SK_KEY),
        ("github_token", _RE_GITHUB_TOKEN),
        ("slack_token", _RE_SLACK_TOKEN),
        ("google_api_key", _RE_GOOGLE_API_KEY),
    ):
        out, n = pattern.subn(f"<REDACTED:{kind}>", out)
        if report is not None and n:
            report.add(kind, n, safe_loc)

    before = out
    for kind, pattern in _COUNT_PATTERNS[6:]:
        matches = len(pattern.findall(before))
        if report is not None and matches:
            report.add(kind, matches, safe_loc)
    out = base_redact(out)

    # ---------- L2/L3: strict 档位（路径、用户名、IP、主机名、域名、邮箱） ----------
    if profile == "strict":
        builtins = session.config.builtins if session is not None else DEFAULT_BUILTINS

        if builtins.get("paths", True):
            ws_candidates: list[str] = []
            if workspace:
                ws_norm = workspace.rstrip("/\\")
                if ws_norm:
                    ws_candidates.append(ws_norm)
            if session is not None:
                for ws_item in session.workspaces:
                    if ws_item not in ws_candidates:
                        ws_candidates.append(ws_item)
            ws_candidates.sort(key=len, reverse=True)
            for ws_norm in ws_candidates:
                if ws_norm and ws_norm in out:
                    n = out.count(ws_norm)
                    placeholder = (
                        session.alias_tag("WS", ws_norm) if session is not None else "<WORKSPACE>"
                    )
                    out = out.replace(ws_norm, placeholder)
                    if report is not None:
                        report.add("workspace_path", n, safe_loc)

            home_dir = (
                home
                if home is not None
                else (session.home if session is not None else str(Path.home()))
            )
            if home_dir:
                hm = home_dir.rstrip("/\\")
                if hm and hm in out:
                    n = out.count(hm)
                    out = out.replace(hm, "<HOME>")
                    if report is not None:
                        report.add("home_path", n, safe_loc)

        if builtins.get("usernames", True):
            n_user = 0

            def _sub_unix_user(m: re.Match[str]) -> str:
                nonlocal n_user
                uname = m.group(2)
                if uname.startswith("<") and uname.endswith(">"):
                    return m.group(0)
                n_user += 1
                tag = session.alias_tag("USER", uname) if session is not None else "<USER>"
                return f"{m.group(1)}{tag}"

            out = _RE_UNIX_USER_PATH.sub(_sub_unix_user, out)

            def _sub_win_user(m: re.Match[str]) -> str:
                nonlocal n_user
                uname = m.group(2)
                if uname.startswith("<") and uname.endswith(">"):
                    return m.group(0)
                n_user += 1
                tag = session.alias_tag("USER", uname) if session is not None else "<USER>"
                return f"{m.group(1)}{tag}"

            out = _RE_WIN_USER_PATH.sub(_sub_win_user, out)
            if report is not None and n_user:
                report.add("username_path", n_user, safe_loc)

        if builtins.get("hosts", True):
            ephemeral_hosts: dict[str, str] = {}

            def sub_host(m: re.Match[str]) -> str:
                host = m.group(2)
                if session is not None:
                    alias = session.alias("HOST", host)
                else:
                    if host not in ephemeral_hosts:
                        ephemeral_hosts[host] = f"HOST_{len(ephemeral_hosts) + 1:03d}"
                    alias = ephemeral_hosts[host]
                return f"{m.group(1)}@{alias}:{m.group(3)}"

            out, n_host = _RE_WRITER_HOST.subn(sub_host, out)
            if report is not None and n_host:
                report.add("hostname", n_host, safe_loc)

            def sub_internal_domain(m: re.Match[str]) -> str:
                dom = m.group(0)
                return (
                    session.alias_tag("HOST", dom.lower())
                    if session is not None
                    else "<INTERNAL_HOST>"
                )

            out, n_dom = _RE_INTERNAL_DOMAIN.subn(sub_internal_domain, out)
            if report is not None and n_dom:
                report.add("internal_domain", n_dom, safe_loc)

        if builtins.get("ips", True):
            n_ssh = 0

            def sub_ssh_target(m: re.Match[str]) -> str:
                nonlocal n_ssh
                octets = _parse_ipv4_octets(m.group(2))
                if octets is None or _is_preserved_ipv4(octets):
                    return m.group(0)
                port_raw = m.group(3)
                if port_raw is not None:
                    port_val = int(port_raw)
                    if port_val < 1 or port_val > 65535:
                        return m.group(0)
                n_ssh += 1
                return "<ssh_target>"

            out = _RE_SSH_TARGET.sub(sub_ssh_target, out)
            if report is not None and n_ssh:
                report.add("ssh_target", n_ssh, safe_loc)

            if session is not None:
                n_priv = 0

                def sub_priv_ip(m: re.Match[str]) -> str:
                    nonlocal n_priv
                    n_priv += 1
                    return session.alias_tag("IP", m.group(0))

                out = _RE_PRIVATE_IP.sub(sub_priv_ip, out)
                if report is not None and n_priv:
                    report.add("internal_ip", n_priv, safe_loc)
            else:
                out, n_ip = _RE_PRIVATE_IP.subn("<INTERNAL_IP>", out)
                if report is not None and n_ip:
                    report.add("internal_ip", n_ip, safe_loc)

            n_pub_ip = 0

            def sub_public_ip(m: re.Match[str]) -> str:
                nonlocal n_pub_ip
                octets = _parse_ipv4_octets(m.group(1))
                if octets is None or _is_preserved_ipv4(octets) or _is_private_ipv4(octets):
                    return m.group(0)
                n_pub_ip += 1
                return session.alias_tag("IP", m.group(1)) if session is not None else "<PUBLIC_IP>"

            out = _RE_PUBLIC_IPV4.sub(sub_public_ip, out)
            if report is not None and n_pub_ip:
                report.add("public_ipv4", n_pub_ip, safe_loc)

        if builtins.get("emails", True):
            n_email = 0

            def sub_email(m: re.Match[str]) -> str:
                nonlocal n_email
                n_email += 1
                return (
                    session.alias_tag("EMAIL", m.group(0).lower())
                    if session is not None
                    else "<EMAIL>"
                )

            out = _RE_EMAIL.sub(sub_email, out)
            if report is not None and n_email:
                report.add("email", n_email, safe_loc)

    # ---------- L4: 自定义关键词与受限正则（standard 与 strict 均生效） ----------
    rules = _normalize_custom_rules(custom_patterns, session)
    for rule in rules:
        if rule.replacement:
            out, n_custom = rule.pattern.subn(rule.replacement, out)
        elif session is not None and rule.is_keyword:
            n_custom = 0

            def _sub_kw(m: re.Match[str]) -> str:
                nonlocal n_custom
                n_custom += 1
                return session.alias_tag("KW", m.group(0).lower())

            out = rule.pattern.sub(_sub_kw, out)
        else:
            out, n_custom = rule.pattern.subn("<REDACTED:custom>", out)
        if report is not None and n_custom:
            report.add(rule.kind, n_custom, safe_loc)

    return out


def redact_obj(
    value: Any,
    *,
    profile: RedactProfile = "standard",
    workspace: str | None = None,
    home: str | None = None,
    custom_patterns: list[tuple[str, re.Pattern[str]]] | list[CompiledCustomRule] | None = None,
    report: RedactReport | None = None,
    path: str = "$",
    session: RedactionSession | None = None,
) -> Any:
    """递归脱敏 JSON 兼容对象中的字符串与动态字典键。"""
    if profile == "none":
        if report is not None:
            report.unredacted = True
        return value

    rules = _normalize_custom_rules(custom_patterns, session)

    if isinstance(value, str):
        return redact_text(
            value,
            profile=profile,
            workspace=workspace,
            home=home,
            custom_patterns=rules,
            report=report,
            location=path,
            session=session,
        )
    if isinstance(value, list):
        return [
            redact_obj(
                item,
                profile=profile,
                workspace=workspace,
                home=home,
                custom_patterns=rules,
                report=report,
                path=f"{path}[{idx}]",
                session=session,
            )
            for idx, item in enumerate(value)
        ]
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and key not in _SAFE_STRUCTURAL_KEYS:
                red_key = redact_text(
                    key,
                    profile=profile,
                    workspace=workspace,
                    home=home,
                    custom_patterns=rules,
                    report=report,
                    location=f"{path}.<key>",
                    session=session,
                )
            else:
                red_key = key
            child_path = f"{path}.{key}"
            red_val = redact_obj(
                item,
                profile=profile,
                workspace=workspace,
                home=home,
                custom_patterns=rules,
                report=report,
                path=child_path,
                session=session,
            )
            if red_key in result and isinstance(red_key, str):
                suffix = 2
                while f"{red_key}__dup{suffix}" in result:
                    suffix += 1
                red_key = f"{red_key}__dup{suffix}"
            result[red_key] = red_val
        return result
    return value


def dry_run_scan(
    value: Any,
    *,
    profile: RedactProfile = "standard",
    workspace: str | None = None,
    home: str | None = None,
    custom_patterns: list[tuple[str, re.Pattern[str]]] | list[CompiledCustomRule] | None = None,
    session: RedactionSession | None = None,
) -> RedactReport:
    """干跑预审：统计待导出对象会命中的脱敏规则与匿名位置，绝不修改原对象也不输出明文。"""
    report = RedactReport(profile=profile)
    redact_obj(
        value,
        profile=profile,
        workspace=workspace,
        home=home,
        custom_patterns=custom_patterns,
        report=report,
        session=session,
    )
    report.by_kind = dict(Counter(report.by_kind).most_common())
    return report


def _as_mapping(obj: Any) -> Mapping[str, Any]:
    return obj if isinstance(obj, Mapping) else {}


def project_session_stats_only(
    audit_doc: Mapping[str, Any],
    *,
    session: RedactionSession | None = None,
    profile: RedactProfile = "strict",
) -> dict[str, Any]:
    """``stats_only`` 白名单投影：仅保留允许导出的统计字段，彻底剥离正文、路径与自由文本。"""
    raw_sess = _as_mapping(audit_doc.get("session"))
    raw_sid = str(raw_sess.get("id") or "")
    raw_cwd = str(raw_sess.get("cwd") or "")

    sid_out = (
        session.alias("SESSION", raw_sid)
        if (session is not None and profile == "strict" and raw_sid)
        else raw_sid
    )
    ws_out = (
        session.alias("WS", raw_cwd.rstrip("/\\"))
        if (session is not None and raw_cwd)
        else ("<WORKSPACE>" if raw_cwd else "")
    )

    raw_diag = _as_mapping(audit_doc.get("diagnostics"))
    issues_val = raw_diag.get("issues")
    raw_issues: list[Any] = issues_val if isinstance(issues_val, list) else []
    safe_issues: list[dict[str, Any]] = []
    for issue in raw_issues:
        if not isinstance(issue, Mapping):
            continue
        safe_issues.append(
            {
                "code": str(issue.get("code") or issue.get("rule") or ""),
                "severity": str(issue.get("severity") or ""),
                "count": issue.get("count", 1),
            }
        )

    raw_tools = _as_mapping(audit_doc.get("tools"))
    tool_counts: dict[str, dict[str, Any]] = {}
    by_tool = _as_mapping(raw_tools.get("by_name"))
    for tname, tstats in by_tool.items():
        if not isinstance(tstats, Mapping):
            continue
        tool_counts[str(tname)] = {
            "calls": int(tstats.get("calls") or 0),
            "errors": int(tstats.get("errors") or 0),
            "avg_ms": tstats.get("avg_ms"),
            "total_ms": tstats.get("total_ms"),
        }

    raw_usage = _as_mapping(audit_doc.get("usage"))
    raw_ctx = _as_mapping(audit_doc.get("context"))
    raw_ver = _as_mapping(audit_doc.get("verification"))
    raw_cancel = _as_mapping(audit_doc.get("cancellations"))
    raw_sub = _as_mapping(audit_doc.get("subagents"))

    projected: dict[str, Any] = {
        "schema_version": audit_doc.get("schema_version", "2.0"),
        "content_mode": "stats_only",
        "data_completeness": audit_doc.get("data_completeness"),
        "session": {
            "id": sid_out,
            "workspace_alias": ws_out,
            "model": raw_sess.get("model"),
            "provider": raw_sess.get("provider"),
            "task_archetype": raw_sess.get("task_archetype"),
            "created_at": raw_sess.get("created_at"),
            "updated_at": raw_sess.get("updated_at"),
            "xsgent_version": raw_sess.get("xsgent_version"),
            "harness_git_sha": raw_sess.get("harness_git_sha"),
        },
        "usage": {
            "llm_calls": raw_usage.get("llm_calls", 0),
            "input_tokens": raw_usage.get("input_tokens", 0),
            "output_tokens": raw_usage.get("output_tokens", 0),
            "cached_tokens": raw_usage.get("cached_tokens", 0),
            "reasoning_tokens": raw_usage.get("reasoning_tokens", 0),
            "total_tokens": raw_usage.get("total_tokens", 0),
            "estimated_cost_usd": raw_usage.get("estimated_cost_usd"),
            "pricing_status": raw_usage.get("pricing_status"),
        },
        "tools": {
            "total_calls": raw_tools.get("total_calls", 0),
            "error_calls": raw_tools.get("error_calls", 0),
            "by_name": tool_counts,
        },
        "context": {
            "compaction_count": raw_ctx.get("compaction_count", 0),
            "max_prompt_tokens": raw_ctx.get("max_prompt_tokens"),
            "avg_prompt_tokens": raw_ctx.get("avg_prompt_tokens"),
        },
        "diagnostics": {
            "health_score": raw_diag.get("health_score"),
            "issue_count": len(safe_issues),
            "issues": safe_issues,
        },
        "verification": {
            "status": raw_ver.get("status"),
            "verified": raw_ver.get("verified"),
            "checks_run": raw_ver.get("checks_run", 0),
        },
        "cancellations": {
            "count": raw_cancel.get("count", 0),
            "late_count": raw_cancel.get("late_count", 0),
        },
        "subagents": {
            "count": len(raw_sub.get("tree", [])) if isinstance(raw_sub.get("tree"), list) else 0,
        },
    }
    return projected
