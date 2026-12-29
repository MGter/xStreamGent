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
import hmac
import math
import os
import re
import secrets
import stat
import tempfile
import tomllib
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.output_filter import redact as base_redact
from xsgent.agent.storage.locks import hold_io_lock
from xsgent.app.audit.events import TASK_ARCHETYPES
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
        super().__init__("脱敏规则已被其他客户端更新")


# ---------- L1: 密钥与凭据（绝不使用等价递增编号） ----------
_RE_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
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
    # A deliberately small grammar, not a blacklist: fixed literal/class
    # atoms, optionally a single terminal repetition of one atom. There are
    # no branches, recursive groups, backrefs, lookarounds or repeated suffixes
    # to cause combinatorial retries. Unsupported legacy expressions fail closed.
    from importlib import import_module

    rc = import_module("re._constants")
    _parser = import_module("re._parser")

    atom_ops = (rc.LITERAL, rc.NOT_LITERAL, rc.IN, rc.ANY, rc.CATEGORY)
    try:
        parsed = list(_parser.parse(pattern, 0))
        if not parsed:
            raise RedactConfigError("空正则不受支持")
        for idx, (op, arg) in enumerate(parsed):
            if op in atom_ops:
                if op == rc.IN and any(
                    inner not in (rc.LITERAL, rc.RANGE, rc.NEGATE, rc.CATEGORY) for inner, _ in arg
                ):
                    raise RedactConfigError("不支持的字符类")
                continue
            if op in (rc.MAX_REPEAT, rc.MIN_REPEAT) and idx == len(parsed) - 1:
                minimum, maximum, body = arg
                if (
                    len(body) == 1
                    and body[0][0] in atom_ops
                    and (idx > 0 or minimum > 0)
                    and (maximum == rc.MAXREPEAT or maximum <= 1024)
                ):
                    continue
            raise RedactConfigError("遗留正则超出安全子集，请改用字面词")
        return re.compile(pattern)
    except (re.error, OverflowError, RecursionError) as exc:
        raise RedactConfigError("非法自定义正则") from exc


def _safe_regular_file(target: Path) -> None:
    try:
        info = target.lstat()
    except FileNotFoundError:
        return
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & 0x400
    ):
        raise RedactConfigError("脱敏规则文件不是可信的普通文件")


def _read_private(target: Path, limit: int) -> bytes:
    _safe_regular_file(target)
    fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RedactConfigError("不可信的脱敏规则文件")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > limit:
        raise RedactConfigError("脱敏规则文件超限")
    return data


def _compute_revision(raw_text: str, target: Path) -> str:
    """Opaque cross-process revision, keyed by a private per-directory secret."""
    key = target.with_name(".audit-redact-revision-key")
    lock = target.with_name(".audit-redact-revision-key.lock")
    _safe_regular_file(lock)
    with hold_io_lock(lock, exclusive=True, blocking=True) as acquired:
        if not acquired:
            raise RedactConfigError("无法读取规则版本密钥")
        try:
            material = _read_private(key, 32)
        except FileNotFoundError:
            material = secrets.token_bytes(32)
            fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(material)
                handle.flush()
                os.fsync(handle.fileno())
        if len(material) != 32:
            raise RedactConfigError("规则版本密钥损坏")
        if os.name == "posix" and stat.S_IMODE(key.stat().st_mode) & 0o077:
            raise RedactConfigError("规则版本密钥权限不安全")
    return hmac.new(material, raw_text.encode("utf-8"), hashlib.sha256).hexdigest()


def load_redact_rules_config(
    path: Path | None = None,
    *,
    strict_fail: bool = True,
) -> RedactRulesConfig:
    """加载 ``audit_redact.toml``（兼容 v1 ``terms``/``patterns`` 与 v2 结构化格式）。

    默认 ``strict_fail=True``（Fail-closed）：非法 TOML/字段/正则抛 ``RedactConfigError``。
    """
    target = path if path is not None else custom_redact_config_path()
    _safe_regular_file(target)
    if not target.exists():
        return RedactRulesConfig(revision="empty")
    try:
        raw_text = _read_private(target, 256 * 1024).decode("utf-8")
        data = tomllib.loads(raw_text)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        if strict_fail:
            raise RedactConfigError("无法解析脱敏规则文件") from exc
        return RedactRulesConfig(revision="error")

    if not isinstance(data, dict):
        raise RedactConfigError("脱敏规则文件根节点必须是 TOML table")

    revision = _compute_revision(raw_text, target)
    raw_version = data.get("schema_version", 1)
    if type(raw_version) is not int or raw_version not in (1, 2):
        raise RedactConfigError("不支持的脱敏规则版本")
    schema_version = raw_version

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
            if k not in builtins or type(v) is not bool:
                raise RedactConfigError("非法内置脱敏规则配置")
            builtins[k] = v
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

    _validate_keywords(keywords)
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
    ]
    # TOML root keys must precede table headers, or patterns are silently
    # interpreted as builtins. A save must preserve the legacy regex rules.
    if config.legacy_regex_patterns:
        pats = ", ".join(_toml_quote(p) for p in config.legacy_regex_patterns)
        lines.append(f"legacy_regex_patterns = [{pats}]")
    lines.extend(("", "[builtins]"))
    for key in sorted(DEFAULT_BUILTINS):
        val = True if key == "secrets" else bool(config.builtins.get(key, True))
        lines.append(f"{key} = {'true' if val else 'false'}")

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
    _validate_keywords(config.keywords)
    target.parent.mkdir(parents=True, exist_ok=True)
    _safe_regular_file(target)
    lock_path = target.with_name(f".{target.name}.lock")

    _safe_regular_file(lock_path)
    with hold_io_lock(lock_path, exclusive=True, blocking=True) as locked:
        if not locked:
            raise RedactConfigError("无法获取脱敏规则协调锁")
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
        if len(toml_text.encode("utf-8")) > 256 * 1024:
            raise RedactConfigError("脱敏规则文件超限")
        new_rev = _compute_revision(toml_text, target)

        fd, tmp_name = tempfile.mkstemp(prefix=".audit_redact.", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                # Persist precisely the bytes used to compute the CAS revision.
                # Windows text mode would otherwise expand LF to CRLF.
                fh.write(toml_text.encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            with contextlib.suppress(OSError):
                os.chmod(tmp_name, 0o600)
            _safe_regular_file(target)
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


def _validate_keywords(keywords: Sequence[KeywordRule]) -> None:
    if len(keywords) > MAX_CUSTOM_KEYWORDS + 100:
        raise RedactConfigError("脱敏关键词数量超限")
    total = 0
    for kw in keywords:
        if kw.replacement:
            raise RedactConfigError("不允许自定义替换文本，请使用默认占位符")
        if (
            not isinstance(kw.term, str)
            or not kw.term.strip()
            or len(kw.term) > MAX_KEYWORD_LENGTH
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in kw.term)
        ):
            raise RedactConfigError("关键词为空、含控制字符或过长")
        total += len(kw.term.encode("utf-8"))
    if total > 256 * 1024:
        raise RedactConfigError("脱敏关键词总量超限")


def compile_custom_rules(
    config: RedactRulesConfig | None = None,
    *,
    adhoc_keywords: Sequence[str | KeywordRule] = (),
) -> list[CompiledCustomRule]:
    """将配置文件规则与本次导出临时关键词编译为最长词优先规则列表。"""
    if len(adhoc_keywords) > 100:
        raise RedactConfigError("临时关键词数量超限")
    if config is not None:
        _validate_keywords(config.keywords)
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

    _validate_keywords(kw_rules)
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
            if sum(self._counters.values()) >= 100_000:
                raise RedactConfigError("脱敏别名数量超限")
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
    out = re.sub(
        r"""(?i)\b(password|passwd|passphrase|secret|api[_-]?key|token|credential)
                    ["']?\s*[:=]\s*["']?\d+\b""",
        "<REDACTED:secret>",
        out,
        flags=re.X,
    )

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

    # Overlapping built-in redactions can split a business term such that a
    # second search no longer sees it. If one disappears without producing a
    # custom hit, omit the original string rather than leave its suffix.
    if rules and any(rule.pattern.search(text) and not rule.pattern.search(out) for rule in rules):
        # The normal replacement above handled visible matches. Conservatively
        # replace a string only where an original rule overlaps a built-in
        # secret or a workspace path, which would otherwise leak fragments.
        spans = [(m.start(), m.end()) for _, p in _COUNT_PATTERNS for m in p.finditer(text)]
        for ws in session.workspaces if session is not None else []:
            spans.extend((m.start(), m.end()) for m in re.finditer(re.escape(ws), text))
        if any(
            m.start() < end and start < m.end()
            for rule in rules
            for m in rule.pattern.finditer(text)
            for start, end in spans
        ):
            return "<REDACTED:overlap>"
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
    """统计白名单逐字段投影；未知字段、自由文本及非数值计量一律省略。"""
    aliases = session or RedactionSession(profile=profile, config=RedactRulesConfig())

    def alias(category: str, value: Any) -> str | None:
        return aliases.alias(category, value) if isinstance(value, str) and value else None

    def number(value: Any) -> int | float | None:
        if type(value) is int and value >= 0:
            return value
        if type(value) is float and math.isfinite(value) and value >= 0:
            return value
        return None

    def enum(value: Any, allowed: tuple[str, ...]) -> str | None:
        return value if isinstance(value, str) and value in allowed else None

    sess = _as_mapping(audit_doc.get("session"))
    diag = _as_mapping(audit_doc.get("diagnostics"))
    tools = _as_mapping(audit_doc.get("tools"))
    usage = _as_mapping(audit_doc.get("usage"))
    if not usage:
        usage = _as_mapping(_as_mapping(audit_doc.get("tokens_and_cost")).get("combined"))
    requests = audit_doc.get("requests")
    raw_tool_rows = tools.get("by_tool")
    tool_rows = (
        [(r.get("tool"), r) for r in raw_tool_rows if isinstance(r, Mapping)]
        if isinstance(raw_tool_rows, list)
        else list(_as_mapping(tools.get("by_name")).items())
    )
    tool_counts: dict[str, Any] = {}
    for name, raw in tool_rows:
        if not isinstance(raw, Mapping):
            continue
        label = alias("TOOL", name)
        if label is None:
            continue
        tool_counts[label] = {
            "calls": number(raw.get("calls")),
            "errors": number(raw.get("errors")),
            "avg_ms": number(raw.get("avg_ms")),
            "total_ms": number(raw.get("total_ms")),
        }
    issues = diag.get("findings", diag.get("issues"))
    safe_issues = []
    for issue in issues if isinstance(issues, list) else []:
        if not isinstance(issue, Mapping):
            continue
        code = issue.get("code") or issue.get("rule")
        code = code if isinstance(code, str) and re.fullmatch(r"R[0-9]{2}", code) else None
        safe_issues.append(
            {
                "code": code,
                "severity": enum(issue.get("severity"), ("info", "warning", "error", "critical")),
                "count": number(issue.get("count")),
            }
        )
    context = _as_mapping(audit_doc.get("context"))
    verification = _as_mapping(audit_doc.get("verification"))
    cancel = _as_mapping(audit_doc.get("cancellations"))
    subs = _as_mapping(audit_doc.get("subagents")).get("tree")
    cwd = sess.get("cwd")
    return {
        "schema_version": "2.0",
        "content_mode": "stats_only",
        "data_completeness": enum(
            audit_doc.get("data_completeness"), ("full", "legacy", "partial")
        ),
        "session": {
            "id": alias("SESSION", sess.get("id")),
            "workspace_alias": alias("WS", cwd.rstrip("/\\") if isinstance(cwd, str) else None),
            "model": alias("MODEL", sess.get("model")),
            "provider": alias("PROVIDER", sess.get("provider")),
            "task_archetype": enum(
                sess.get("task_archetype"),
                TASK_ARCHETYPES,
            ),
        },
        "usage": {
            "llm_calls": len(requests)
            if isinstance(requests, list)
            else number(usage.get("llm_calls")),
            "input_tokens": number(usage.get("input_tokens", usage.get("prompt_tokens"))),
            "output_tokens": number(usage.get("output_tokens", usage.get("completion_tokens"))),
            "cached_tokens": number(usage.get("cached_tokens")),
            "reasoning_tokens": number(usage.get("reasoning_tokens")),
            "total_tokens": number(usage.get("total_tokens")),
        },
        "tools": {
            "total_calls": number(tools.get("total_calls", tools.get("total"))),
            "error_calls": number(tools.get("error_calls", tools.get("errors"))),
            "by_name": tool_counts,
        },
        "context": {
            "compaction_count": number(context.get("compaction_count")),
            "max_prompt_tokens": number(context.get("max_prompt_tokens")),
            "avg_prompt_tokens": number(context.get("avg_prompt_tokens")),
        },
        "diagnostics": {
            "health_score": number(diag.get("health_score")),
            "issue_count": len(safe_issues),
            "issues": safe_issues,
        },
        "verification": {
            "status": enum(verification.get("status"), ("passed", "failed", "unknown")),
            "verified": verification.get("verified")
            if type(verification.get("verified")) is bool
            else None,
            "checks_run": number(verification.get("checks_run")),
        },
        "cancellations": {
            "count": number(cancel.get("count")),
            "late_count": number(cancel.get("late_count")),
        },
        "subagents": {"count": len(subs) if isinstance(subs, list) else None},
    }
