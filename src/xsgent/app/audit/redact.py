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
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.storage.locks import hold_io_lock
from xsgent.app.audit.cancellations import CANONICAL_CANCEL_REASONS
from xsgent.app.audit.events import TASK_ARCHETYPES
from xsgent.config import xsgent_home
from xsgent.redact_engine import (
    CustomRegexRule,
    CustomTermRule,
    RedactionError,
    RedactionPolicySnapshot,
    RedactionResult,
    RedactionScope,
    collect_credential_values,
    is_sensitive_field,
    project_title_from_workspace,
)
from xsgent.redact_engine import redact as engine_redact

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
    "urls": True,
    "paths": True,
    "usernames": True,
    "projects": True,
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


AliasScopeMode = Literal["per_export", "recipient_scope"]


@dataclass
class RedactRulesConfig:
    """``audit_redact.toml`` 的结构化配置（兼容 v1 与 v2）。"""

    schema_version: int = 2
    default_profile: Literal["standard", "strict"] = "strict"
    builtins: dict[str, bool] = field(default_factory=lambda: dict(DEFAULT_BUILTINS))
    keywords: list[KeywordRule] = field(default_factory=list)
    legacy_regex_patterns: list[str] = field(default_factory=list)
    revision: str = "empty"
    alias_scope: AliasScopeMode = "per_export"
    recipient_scope_id: str = ""
    mask_project_titles: bool = True

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "revision": self.revision,
            "default_profile": self.default_profile,
            "builtins": dict(self.builtins),
            "keywords": [kw.to_dict() for kw in self.keywords],
            "legacy_regex_count": len(self.legacy_regex_patterns),
            "alias_scope": self.alias_scope,
            "recipient_scope_id": self.recipient_scope_id,
            "mask_project_titles": self.mask_project_titles,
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


_RE_SAFE_SCOPE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def load_or_create_recipient_scope_key(
    scope_id: str,
    *,
    base_dir: Path | None = None,
) -> bytes:
    """为显式 ``recipient_scope`` 审计模式原子加载或创建独立 32 字节 HMAC 密钥（0600）。"""
    cleaned = scope_id.strip()
    if not _RE_SAFE_SCOPE_ID.fullmatch(cleaned):
        raise RedactConfigError("recipient_scope_id 非法：仅允许 1–64 位字母、数字、._-")
    # The portable per-export mode never needs this persistent secret.
    # Until native ACL verification exists, do not pretend chmod(0600) on
    # Windows provides a private persistent recipient key.
    if os.name != "posix":
        raise RedactConfigError("当前平台未验证持久作用域密钥权限；请使用单包随机短码")
    key_dir = (base_dir if base_dir is not None else xsgent_home() / "privacy").absolute()
    key_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    dir_stat = key_dir.lstat()
    if (
        not stat.S_ISDIR(dir_stat.st_mode)
        or stat.S_ISLNK(dir_stat.st_mode)
        or dir_stat.st_uid != os.getuid()
        or stat.S_IMODE(dir_stat.st_mode) & 0o077
    ):
        raise RedactConfigError("密钥目录不可信或权限不安全（需要私有 0700 目录）")
    target = key_dir / f"audit-scope-{cleaned}.key"
    lock = key_dir / f".audit-scope-{cleaned}.key.lock"
    _safe_regular_file(lock)
    with hold_io_lock(lock, exclusive=True, blocking=True) as acquired:
        if not acquired:
            raise RedactConfigError("无法获取审计作用域密钥锁")
        try:
            material = _read_private(target, 32)
        except FileNotFoundError:
            material = secrets.token_bytes(32)
            fd = os.open(
                target,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    fd = -1
                    handle.write(material)
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                if fd >= 0:
                    os.close(fd)
        if len(material) != 32:
            raise RedactConfigError("审计作用域密钥损坏")
        if os.name == "posix":
            st = target.lstat()
            if stat.S_IMODE(st.st_mode) & 0o077:
                raise RedactConfigError("审计作用域密钥权限不安全（必须 0600）")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise RedactConfigError("审计作用域密钥属主不匹配")
    return material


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

    alias_scope_raw = str(data.get("alias_scope") or "per_export").strip().lower()
    if alias_scope_raw not in ("per_export", "recipient_scope"):
        raise RedactConfigError(f"不支持的 alias_scope：{alias_scope_raw!r}")
    alias_scope: AliasScopeMode = (
        "recipient_scope" if alias_scope_raw == "recipient_scope" else "per_export"
    )
    recipient_scope_id = str(data.get("recipient_scope_id") or "").strip()
    if alias_scope == "recipient_scope" and not _RE_SAFE_SCOPE_ID.fullmatch(recipient_scope_id):
        raise RedactConfigError("recipient_scope 模式必须提供合法的 recipient_scope_id")
    raw_mask_projects = data.get("mask_project_titles", builtins.get("projects", True))
    if not isinstance(raw_mask_projects, bool):
        raise RedactConfigError("mask_project_titles 必须是布尔值")

    return RedactRulesConfig(
        schema_version=schema_version,
        default_profile=default_profile,
        builtins=builtins,
        keywords=keywords,
        legacy_regex_patterns=legacy_patterns,
        revision=revision,
        alias_scope=alias_scope,
        recipient_scope_id=recipient_scope_id,
        mask_project_titles=raw_mask_projects,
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
        f"alias_scope = {_toml_quote(config.alias_scope)}",
        f"mask_project_titles = {'true' if config.mask_project_titles else 'false'}",
    ]
    if config.recipient_scope_id:
        lines.append(f"recipient_scope_id = {_toml_quote(config.recipient_scope_id)}")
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
            alias_scope=config.alias_scope,
            recipient_scope_id=config.recipient_scope_id,
            mask_project_titles=config.mask_project_titles,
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
        project_titles: Iterable[str] = (),
        home: str | None = None,
        alias_scope: AliasScopeMode | None = None,
        recipient_scope_id: str | None = None,
        scope_key: bytes | None = None,
    ) -> None:
        self.profile: RedactProfile = profile
        self.config: RedactRulesConfig = (
            config if config is not None else load_redact_rules_config(strict_fail=True)
        )
        self._adhoc_keywords: list[KeywordRule] = [
            item if isinstance(item, KeywordRule) else KeywordRule(term=str(item).strip())
            for item in adhoc_keywords
            if (isinstance(item, KeywordRule) and item.term.strip())
            or (isinstance(item, str) and item.strip())
        ]
        self.compiled_rules: list[CompiledCustomRule] = compile_custom_rules(
            self.config, adhoc_keywords=adhoc_keywords
        )
        self.home: str = home if home is not None else str(Path.home())
        self._maps: dict[str, dict[str, str]] = {}
        self._counters: dict[str, int] = {}
        self._workspaces: list[str] = []
        self._project_titles: list[str] = []
        self.alias_scope: AliasScopeMode = alias_scope or self.config.alias_scope
        self.recipient_scope_id: str = (
            recipient_scope_id if recipient_scope_id is not None else self.config.recipient_scope_id
        )
        if scope_key is not None:
            resolved_key = scope_key
            resolved_scope_id = self.recipient_scope_id or "custom"
        elif self.alias_scope == "recipient_scope" and self.recipient_scope_id:
            resolved_key = load_or_create_recipient_scope_key(self.recipient_scope_id)
            resolved_scope_id = f"recipient:{self.recipient_scope_id}"
        else:
            resolved_key = secrets.token_bytes(32)
            resolved_scope_id = "per_export"
        self.engine_scope: RedactionScope = RedactionScope(
            key=resolved_key,
            purpose="audit",
            scope_id=resolved_scope_id,
        )
        for ws in workspaces:
            self.register_workspace(ws)
        for title in project_titles:
            self.register_project_title(title)

    def register_project_title(self, title: str | None) -> None:
        if not title:
            return
        cleaned = title.strip()
        if cleaned and cleaned not in self._project_titles:
            self._project_titles.append(cleaned)

    @property
    def project_titles(self) -> list[str]:
        return list(self._project_titles)

    def register_workspace(self, workspace: str | None) -> str | None:
        if not workspace:
            return None
        norm = workspace.rstrip("/\\")
        if not norm:
            return None
        if norm not in self._workspaces:
            self._workspaces.append(norm)
            self._workspaces.sort(key=len, reverse=True)
        derived_title = project_title_from_workspace(norm)
        if derived_title:
            self.register_project_title(derived_title)
        return self.alias("WS", norm)

    def to_policy_snapshot(
        self,
        *,
        profile: RedactProfile | None = None,
        extra_workspace: str | None = None,
        extra_home: str | None = None,
        custom_patterns: list[tuple[str, re.Pattern[str]]] | list[CompiledCustomRule] | None = None,
    ) -> RedactionPolicySnapshot:
        prof = profile if profile is not None else self.profile
        builtins = self.config.builtins
        ws_list = list(self._workspaces)
        proj_list = list(self._project_titles)
        if extra_workspace:
            ws_norm = extra_workspace.rstrip("/\\")
            if ws_norm and ws_norm not in ws_list:
                ws_list.append(ws_norm)
            t = project_title_from_workspace(ws_norm)
            if t and t not in proj_list:
                proj_list.append(t)

        custom_terms: list[CustomTermRule] = []
        custom_regexes: list[CustomRegexRule] = []
        if custom_patterns is not None:
            for item in _normalize_custom_rules(custom_patterns, self):
                custom_regexes.append(
                    CustomRegexRule(
                        pattern=item.pattern,
                        kind=item.kind,
                        reversible=False,
                    )
                )
        else:
            for kw in (*self.config.keywords, *self._adhoc_keywords):
                if kw.enabled and kw.term.strip():
                    custom_terms.append(
                        CustomTermRule(
                            term=kw.term.strip(),
                            rule_id=kw.id,
                            case_sensitive=kw.case_sensitive,
                            word_boundary=kw.word_boundary,
                            enabled=True,
                        )
                    )
            for idx, raw_pat in enumerate(self.config.legacy_regex_patterns, start=1):
                custom_regexes.append(
                    CustomRegexRule(
                        pattern=validate_safe_regex(raw_pat),
                        kind=f"custom_regex_{idx}",
                        reversible=False,
                    )
                )

        return RedactionPolicySnapshot(
            profile=prof,
            mask_secrets=True,
            mask_project_titles=bool(
                self.config.mask_project_titles and builtins.get("projects", True)
            ),
            mask_paths=bool(builtins.get("paths", True)),
            mask_hosts=bool(builtins.get("hosts", True)),
            mask_ips=bool(builtins.get("ips", True)),
            mask_users=bool(builtins.get("usernames", True)),
            mask_emails=bool(builtins.get("emails", True)),
            mask_urls=bool(builtins.get("urls", True)),
            mask_custom_terms=True,
            mask_ssh_identities=bool(prof == "strict" and builtins.get("identifiers", True)),
            mask_macs=bool(prof == "strict" and builtins.get("ips", True)),
            expand_custom_fqdn=prof == "strict",
            workspaces=tuple(ws_list),
            project_titles=tuple(proj_list),
            home_dir=extra_home if extra_home is not None else self.home,
            custom_terms=tuple(custom_terms),
            custom_regexes=tuple(custom_regexes),
            revision=self.config.revision,
        )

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


def redact_text_detailed(
    text: str,
    *,
    profile: RedactProfile = "standard",
    workspace: str | None = None,
    home: str | None = None,
    custom_patterns: list[tuple[str, re.Pattern[str]]] | list[CompiledCustomRule] | None = None,
    report: RedactReport | None = None,
    location: str | None = None,
    session: RedactionSession | None = None,
    structured_field_kind: str | None = None,
    secret_values: tuple[str, ...] = (),
) -> RedactionResult:
    """委托 L0 统一引擎执行结构化脱敏，返回含安全分段与计数的 ``RedactionResult``。"""
    if not text:
        return RedactionResult(text="", segments=(), counts={}, status="ok")
    if profile == "none":
        if report is not None:
            report.unredacted = True
        return engine_redact(
            text,
            policy_snapshot=RedactionPolicySnapshot(profile="none"),
            scope=session.engine_scope if session is not None else RedactionScope(),
        )

    safe_loc = _sanitize_location_standalone(location, session)
    if session is not None:
        policy = session.to_policy_snapshot(
            profile=profile,
            extra_workspace=workspace,
            extra_home=home,
            custom_patterns=custom_patterns,
        )
        scope = session.engine_scope
    else:
        cfg = load_redact_rules_config(strict_fail=True)
        temp_sess = RedactionSession(
            profile=profile,
            config=cfg,
            workspaces=[workspace] if workspace else (),
            home=home,
        )
        policy = temp_sess.to_policy_snapshot(
            profile=profile,
            extra_workspace=workspace,
            extra_home=home,
            custom_patterns=custom_patterns,
        )
        scope = temp_sess.engine_scope

    if secret_values:
        policy = replace(policy, secret_values=secret_values)
    try:
        result = engine_redact(
            text,
            policy_snapshot=policy,
            scope=scope,
            structured_field_kind=structured_field_kind,
        )
    except RedactionError as exc:
        raise RedactConfigError(f"脱敏引擎中止（{exc.code}）") from exc

    if report is not None:
        for kind, count in result.counts.items():
            report.add(kind, count, safe_loc)
    return result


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
    secret_values: tuple[str, ...] = (),
) -> str:
    """按档位脱敏一段文本；可选写入 ``report``（统一委托 L0 脱敏引擎）。"""
    return redact_text_detailed(
        text,
        profile=profile,
        workspace=workspace,
        home=home,
        custom_patterns=custom_patterns,
        report=report,
        location=location,
        session=session,
        secret_values=secret_values,
    ).text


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
    _known_secrets: tuple[str, ...] | None = None,
) -> Any:
    """递归脱敏 JSON 兼容对象中的字符串与动态字典键。"""
    if profile == "none":
        if report is not None:
            report.unredacted = True
        return value

    if _known_secrets is None:
        if session is None:
            session = RedactionSession(
                profile=profile, workspaces=(workspace,) if workspace else (), home=home
            )
        try:
            _known_secrets = collect_credential_values(value)
        except RedactionError as exc:
            raise RedactConfigError(f"脱敏引擎中止（{exc.code}）") from None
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
            secret_values=_known_secrets,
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
                _known_secrets=_known_secrets,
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
                    secret_values=_known_secrets,
                )
            else:
                red_key = key
            child_path = f"{path}.{key}"
            if isinstance(key, str) and is_sensitive_field(key) and item not in (None, ""):
                # Structured credential names carry context the bare value lacks.
                # Mask the whole value, including lists/objects and numbers.
                red_val = "<REDACTED:secret>"
                if report is not None:
                    report.add("secret", 1, _sanitize_location_standalone(child_path, session))
            elif (
                isinstance(key, str)
                and key in {"project_title", "project_name"}
                and isinstance(item, str)
            ):
                red_val = redact_text_detailed(
                    item,
                    profile=profile,
                    workspace=workspace,
                    home=home,
                    custom_patterns=rules,
                    report=report,
                    location=child_path,
                    session=session,
                    structured_field_kind="PROJECT",
                    secret_values=_known_secrets,
                ).text
            else:
                red_val = redact_obj(
                    item,
                    profile=profile,
                    workspace=workspace,
                    home=home,
                    custom_patterns=rules,
                    report=report,
                    path=child_path,
                    session=session,
                    _known_secrets=_known_secrets,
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
    include_cost: bool = False,
) -> dict[str, Any]:
    """统计白名单逐字段投影；未知字段、自由文本及非数值计量一律省略。"""
    aliases = session or RedactionSession(profile=profile, config=RedactRulesConfig())

    def alias(category: str, value: Any) -> str | None:
        return aliases.alias(category, value) if isinstance(value, str) and value else None

    def number(value: Any) -> int | float | None:
        if type(value) is int and value >= 0:
            return value
        if type(value) is float and math.isfinite(value) and 0 <= value <= 2**63 - 1:
            return value
        return None

    def enum(value: Any, allowed: tuple[str, ...]) -> str | None:
        return value if isinstance(value, str) and value in allowed else None

    sess = _as_mapping(audit_doc.get("session"))
    diag = _as_mapping(audit_doc.get("diagnostics"))
    tools = _as_mapping(audit_doc.get("tools"))
    tc = _as_mapping(audit_doc.get("tokens_and_cost"))
    usage = _as_mapping(audit_doc.get("usage"))
    if not usage:
        usage = _as_mapping(tc.get("combined"))
    requests = audit_doc.get("requests")

    # AC-040: observed routes in tokens_and_cost.by_model (single route backfills model;
    # multiple routes keep session.model=None and expose anonymized usage.by_model).
    def project_models(raw_models: Any) -> dict[str, dict[str, Any]]:
        projected: dict[str, dict[str, Any]] = {}
        for model_name, raw_row in _as_mapping(raw_models).items():
            if (
                not isinstance(model_name, str)
                or not model_name.strip()
                or not isinstance(raw_row, Mapping)
            ):
                continue
            m_alias = alias("MODEL", model_name)
            if m_alias is None:
                continue
            projected[m_alias] = {
                "calls": number(raw_row.get("calls")),
                "measured": number(raw_row.get("measured")),
                "input_tokens": number(raw_row.get("input_tokens", raw_row.get("prompt_tokens"))),
                "output_tokens": number(
                    raw_row.get("output_tokens", raw_row.get("completion_tokens"))
                ),
                "cached_tokens": number(raw_row.get("cached_tokens")),
                "cache_write_tokens": number(raw_row.get("cache_write_tokens")),
                "reasoning_tokens": number(raw_row.get("reasoning_tokens")),
                "total_tokens": number(raw_row.get("total_tokens")),
            }
        return projected

    safe_by_model = project_models(tc.get("by_model"))
    safe_aux_by_model = project_models(tc.get("aux_by_model"))
    configured_model = alias("MODEL", sess.get("model"))
    projected_model = next(iter(safe_by_model)) if len(safe_by_model) == 1 else None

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
        dur_samples = number(raw.get("duration_samples"))
        total_ms = number(raw.get("total_ms"))
        avg_ms = number(raw.get("avg_ms"))
        if (
            avg_ms is None
            and isinstance(dur_samples, int)
            and dur_samples > 0
            and total_ms is not None
        ):
            avg_ms = round(total_ms / dur_samples, 2)
        tool_counts[label] = {
            "calls": number(raw.get("calls")),
            "errors": number(raw.get("errors")),
            "duration_samples": dur_samples,
            "duration_coverage": _safe_rate(raw.get("duration_coverage")),
            "avg_ms": avg_ms,
            "total_ms": total_ms,
        }
    issues = diag.get("findings", diag.get("issues"))
    safe_issues = []
    for issue in issues if isinstance(issues, list) else []:
        if not isinstance(issue, Mapping):
            continue
        raw_code = issue.get("rule_id") or issue.get("code") or issue.get("rule")
        code = (
            raw_code
            if isinstance(raw_code, str)
            and (raw_code in _SAFE_RSI_RULES or raw_code in _SAFE_LEGACY_DIAGNOSTIC_IDS)
            else None
        )
        safe_issues.append(
            {
                "code": code,
                "severity": enum(
                    issue.get("severity"),
                    ("critical", "high", "medium", "low", "error", "warning", "info"),
                ),
                "count": number(issue.get("count")),
            }
        )

    # AC-027: read current schema (context_and_cache, outcome_and_rework) with legacy fallback.
    context = _as_mapping(audit_doc.get("context"))
    cc = _as_mapping(audit_doc.get("context_and_cache"))
    raw_compactions = cc.get("compactions")
    compaction_count = (
        len(raw_compactions)
        if isinstance(raw_compactions, list)
        else number(context.get("compaction_count"))
    )
    raw_curve = cc.get("step_curve")
    prompt_samples = [
        p
        for row in (raw_curve if isinstance(raw_curve, list) else [])
        if isinstance(row, Mapping)
        and (p := number(row.get("prompt_tokens", row.get("input_tokens")))) is not None
    ]
    max_prompt = max(prompt_samples) if prompt_samples else number(context.get("max_prompt_tokens"))
    avg_prompt = (
        round(sum(prompt_samples) / len(prompt_samples))
        if prompt_samples
        else number(context.get("avg_prompt_tokens"))
    )

    outcome = _as_mapping(audit_doc.get("outcome_and_rework"))
    evl = _as_mapping(outcome.get("edit_verify_loop"))
    verification = _as_mapping(audit_doc.get("verification"))
    checks_run = (
        number(evl.get("verify_runs"))
        if "verify_runs" in evl
        else number(verification.get("checks_run"))
    )

    uf = _as_mapping(outcome.get("user_friction"))
    cancel = _as_mapping(audit_doc.get("cancellations"))
    cancel_count = (
        number(uf.get("cancellations_total"))
        if "cancellations_total" in uf
        else number(cancel.get("count"))
    )
    cancel_late = (
        number(uf.get("cancellations_late"))
        if "cancellations_late" in uf
        else number(cancel.get("late_count"))
    )

    raw_completeness = audit_doc.get("data_completeness")
    if raw_completeness == "partial (legacy)":
        norm_completeness: str | None = "legacy"
    else:
        norm_completeness = enum(raw_completeness, ("full", "legacy", "partial"))

    subs = _as_mapping(audit_doc.get("subagents")).get("tree")
    cwd = sess.get("cwd")
    return {
        "schema_version": "2.0",
        "content_mode": "stats_only",
        "data_completeness": norm_completeness,
        "session": {
            "id": alias("SESSION", sess.get("id")),
            "workspace_alias": alias("WS", cwd.rstrip("/\\") if isinstance(cwd, str) else None),
            "model": projected_model,
            "configured_model": configured_model,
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
            "main_cache_write_tokens": number(tc.get("cache_write_tokens")),
            "main_cache_write_5m_tokens": number(tc.get("cache_write_5m_tokens")),
            "main_cache_write_1h_tokens": number(tc.get("cache_write_1h_tokens")),
            "reasoning_tokens": number(usage.get("reasoning_tokens")),
            "total_tokens": number(usage.get("total_tokens")),
            **({"by_model": safe_by_model} if safe_by_model else {}),
            **({"aux_by_model": safe_aux_by_model} if safe_aux_by_model else {}),
        },
        "tools": {
            "total_calls": number(tools.get("total_calls", tools.get("total"))),
            "error_calls": number(tools.get("error_calls", tools.get("errors"))),
            "by_name": tool_counts,
        },
        "context": {
            "compaction_count": compaction_count,
            "max_prompt_tokens": max_prompt,
            "avg_prompt_tokens": avg_prompt,
            **(
                {"cache_write_reporting_coverage": coverage}
                if (coverage := _safe_rate(cc.get("cache_write_reporting_coverage"))) is not None
                else {}
            ),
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
            "checks_run": checks_run,
        },
        "cancellations": {
            "count": cancel_count,
            "late_count": cancel_late,
        },
        **({"cost": project_cost_stats_only(audit_doc)} if include_cost else {}),
        "subagents": {"count": len(subs) if isinstance(subs, list) else None},
    }


_SAFE_CANCEL_REASONS: frozenset[str] = CANONICAL_CANCEL_REASONS | frozenset(
    {"user_cancel", "error", "interrupted", "disconnect", "other"}
)
_SAFE_RSI_STATUSES = frozenset(
    {
        "open",
        "recurring",
        "resolved",
        "mitigated",
        "unknown",
        "unreviewed",
        "flagged",
        "verified_resolved",
        "unverified_resolved",
        "needs_review",
    }
)
_SAFE_RSI_RULES = frozenset(
    {
        "R01_CMD_TIMEOUT",
        "R02_CMD_RETRY_LOOP",
        "R03_REPEAT_GUARD",
        "R04_EDIT_FRICTION",
        "R05_SANDBOX_FRICTION",
        "R06_CACHE_THRASHING",
        "R07_SPILL_RECALL_HIGH",
        "R08_COMPACTION_CHURN",
        "R09_DEAD_CONTEXT_TAX",
        "R10_SUBAGENT_NEG_ROI",
        "R11_TOOL_OUTPUT_BLOAT",
        "R12_APPROVAL_BOTTLENECK",
        "R13_SILENT_CONTEXT_TRIM",
        "R13B_ROLLING_TOOL_FOLD",
        "R13C_LEGACY_TRIM_UNKNOWN",
        "R14_COMPACTION_AMNESIA",
        "R15_OUTPUT_TRUNCATION",
        "R16_UNVERIFIED_OR_CHURNING_EDITS",
        "R17_FILTER_UNDERREPORT_SUSPECT",
        "R18_USER_STEERING_FRICTION",
        "TOOL_ERROR",
        "CMD_TIMEOUT",
        "CMD_NONZERO_EXIT",
        "CMD_SANDBOX_DENIED",
        "R13B",
    }
)
# Only fixed canonical prefixes are valid legacy diagnostic identifiers.
_SAFE_LEGACY_DIAGNOSTIC_IDS = frozenset(
    rule.split("_", 1)[0]
    for rule in _SAFE_RSI_RULES
    if re.fullmatch(r"R[0-9]{2}[A-Z]?(?:_.*)?", rule)
)
_SAFE_COST_CATEGORIES: frozenset[str] = frozenset(
    {
        "compaction_churn",
        "hard_context_loss",
        "user_interjection",
        "late_cancellation",
        "tool_error",
        "retry_waste",
        "duplicate_read",
        "schema_tax",
        "unattributed",
    }
)
_SAFE_CHOICE_OUTCOMES: tuple[str, ...] = (
    "picked",
    "extended",
    "rewritten",
    "custom",
    "ignored",
)
_SAFE_CHOICE_SOURCES: tuple[str, ...] = ("suggest", "ask", "approval")


def _safe_nonneg_num(value: Any) -> int | float | None:
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    if type(value) is float and math.isfinite(value) and 0 <= value <= 2**63 - 1:
        return value
    return None


def _safe_nonneg_int(value: Any) -> int | None:
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    return None


def _safe_rate(value: Any) -> float | None:
    if type(value) in (int, float) and 0 <= value <= 1 and math.isfinite(float(value)):
        return round(float(value), 4)
    return None


def project_cost_stats_only(audit_doc: Mapping[str, Any]) -> dict[str, Any]:
    """Project measured model-row costs, never price tables or model identifiers.

    Main + auxiliary rows are separate; no double-counted combined totals.
    Unknown measurements/currency remain unknown, not zero. This is a local
    price estimate, not an invoice.
    """
    tc = _as_mapping(audit_doc.get("tokens_and_cost"))
    rows = [
        row
        for section in ("by_model", "aux_by_model")
        for row in _as_mapping(tc.get(section)).values()
        if isinstance(row, Mapping)
    ]
    if not rows:
        # Older audit documents may carry explicit unpriced-call evidence.
        combined = _as_mapping(tc.get("combined"))
        unpriced = _safe_nonneg_int(combined.get("unpriced_calls"))
        return {
            "known_cost_usd": None,
            "cost_coverage": "unpriced" if unpriced else "unknown",
            "priced_calls": None,
            "unpriced_calls": unpriced,
            "basis": "local_price_estimate",
        }
    amounts: list[float] = []
    priced = 0
    unpriced = 0
    unknown = False
    for row in rows:
        calls = _safe_nonneg_int(row.get("calls"))
        measured = _safe_nonneg_int(row.get("measured"))
        if calls is None or measured is None or measured > calls:
            unknown = True
            continue
        cost = _as_mapping(row.get("cost"))
        val = _safe_nonneg_num(cost.get("total_cost"))
        if val is not None and cost.get("currency") == "USD" and measured:
            amounts.append(float(val))
            priced += measured
            unpriced += calls - measured
        else:
            unpriced += calls
    coverage = (
        ("partial" if unpriced or unknown else "complete")
        if amounts
        else ("unknown" if unknown or not unpriced else "unpriced")
    )
    return {
        "known_cost_usd": round(math.fsum(amounts), 6) if amounts else None,
        "cost_coverage": coverage,
        "priced_calls": priced if not unknown else None,
        "unpriced_calls": unpriced if not unknown else None,
        "basis": "local_price_estimate",
    }


def project_rsi_stats_only(
    rsi_doc: Mapping[str, Any],
    *,
    include_cost: bool = False,
    session: RedactionSession | None = None,
) -> dict[str, Any]:
    """RSI 失败登记表专用白名单投影：仅保留规则编号、严重度、计数与优先级数值。"""
    comp = _as_mapping(rsi_doc.get("completeness"))
    cancels = _as_mapping(rsi_doc.get("cancellations"))
    raw_by_reason = _as_mapping(cancels.get("by_reason"))
    safe_by_reason: dict[str, int] = {}
    for k, v in raw_by_reason.items():
        cnt = _safe_nonneg_int(v)
        if cnt is None:
            continue
        bucket = k if isinstance(k, str) and k in _SAFE_CANCEL_REASONS else "other"
        safe_by_reason[bucket] = safe_by_reason.get(bucket, 0) + cnt

    raw_registry = rsi_doc.get("failure_registry", rsi_doc.get("registry"))
    if not isinstance(raw_registry, list):
        raw_registry = rsi_doc.get("entries")
    aliases = session or RedactionSession(profile="strict", config=RedactRulesConfig())
    safe_registry: list[dict[str, Any]] = []
    for entry in raw_registry if isinstance(raw_registry, list) else []:
        if not isinstance(entry, Mapping):
            continue
        raw_rule = entry.get("rule_id") or entry.get("rule") or entry.get("code")
        rule = raw_rule if isinstance(raw_rule, str) and raw_rule in _SAFE_RSI_RULES else None
        if rule is None:
            continue
        sev = entry.get("severity")
        status = entry.get("review_status", entry.get("status"))
        prio = _safe_nonneg_num(entry.get("priority_score", entry.get("priority")))
        subgroup_raw = entry.get("key") or entry.get("prefix") or rule
        group_alias = (
            aliases.alias("GROUP", str(subgroup_raw))
            if isinstance(subgroup_raw, str) and subgroup_raw.strip()
            else aliases.alias("GROUP", rule)
        )
        safe_registry.append(
            {
                "rule": rule,
                "group_alias": group_alias,
                "severity": sev
                if isinstance(sev, str)
                and sev in ("high", "medium", "low", "info", "warning", "error", "critical")
                else None,
                "status": (
                    status if isinstance(status, str) and status in _SAFE_RSI_STATUSES else None
                ),
                "occurrences": _safe_nonneg_int(entry.get("occurrences", entry.get("count"))),
                "affected_sessions": _safe_nonneg_int(entry.get("affected_sessions")),
                "priority_score": round(float(prio), 3) if prio is not None else None,
            }
        )

    raw_board_doc = rsi_doc.get("cost_leaderboard")
    raw_board = raw_board_doc.get("items") if isinstance(raw_board_doc, Mapping) else raw_board_doc
    safe_board: list[dict[str, Any]] = []
    for row in raw_board if isinstance(raw_board, list) else []:
        if not isinstance(row, Mapping):
            continue
        raw_cat = (
            row.get("primary_cause")
            or row.get("category")
            or row.get("root_cause")
            or "unattributed"
        )
        cat = (
            raw_cat
            if isinstance(raw_cat, str) and raw_cat in _SAFE_COST_CATEGORIES
            else "unattributed"
        )
        safe_board.append(
            {
                "category": cat,
                "uncached_input_tokens": _safe_nonneg_int(row.get("uncached_input_tokens")),
                "task_count": _safe_nonneg_int(
                    row.get("affected_tasks", row.get("task_count", row.get("tasks")))
                ),
                "output_tokens": _safe_nonneg_int(row.get("output_tokens")),
                "duration_ms": _safe_nonneg_int(row.get("duration_ms_total")),
                "requests": _safe_nonneg_int(row.get("requests")),
                **(
                    {
                        "known_cost_usd": _safe_nonneg_num(row.get("known_cost_usd")),
                        "priced_requests": _safe_nonneg_int(row.get("priced_requests")),
                        "unpriced_requests": _safe_nonneg_int(row.get("unpriced_requests")),
                    }
                    if include_cost
                    else {}
                ),
            }
        )

    return {
        "schema_version": "2.0",
        "content_mode": "stats_only",
        "sessions_scanned": _safe_nonneg_int(rsi_doc.get("sessions_scanned")) or 0,
        "completeness": {
            "full": _safe_nonneg_int(comp.get("full")) or 0,
            "legacy": _safe_nonneg_int(comp.get("partial (legacy)", comp.get("legacy"))) or 0,
            "partial": _safe_nonneg_int(comp.get("partial")) or 0,
        },
        "cancellations": {
            "total": _safe_nonneg_int(cancels.get("total")) or 0,
            "by_reason": safe_by_reason,
        },
        "registry": safe_registry,
        "cost_leaderboard": safe_board,
        "operational_observations": {
            tag: count
            for tag in (
                "compaction_churn",
                "hard_context_loss",
                "user_interjection",
                "late_cancellation",
            )
            if (
                count := _safe_nonneg_int(
                    _as_mapping(_as_mapping(raw_board_doc).get("operational_observations")).get(tag)
                )
            )
            is not None
        },
        "request_identity_basis": {
            basis: count
            for basis in ("explicit", "event", "legacy_main_step", "legacy_observation", "unknown")
            if (
                count := _safe_nonneg_int(
                    _as_mapping(_as_mapping(raw_board_doc).get("identity_basis")).get(basis)
                )
            )
            is not None
        },
        "cost_leaderboard_partial": bool(_as_mapping(raw_board_doc).get("has_more")),
        "omitted_rules": (len(raw_registry) - len(safe_registry))
        if isinstance(raw_registry, list)
        else None,
    }


def project_choices_stats_only(
    choice_events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """用户选择/建议采纳专用白名单投影：严格丢弃所有自由文本、选项标签与会话 ID。"""
    by_outcome: dict[str, int] = {k: 0 for k in (*_SAFE_CHOICE_OUTCOMES, "other")}
    by_source: dict[str, int] = {k: 0 for k in (*_SAFE_CHOICE_SOURCES, "other")}
    latencies: list[int] = []
    stale_latency_count = 0
    similarities: list[float] = []

    for rec in choice_events:
        if not isinstance(rec, Mapping):
            continue
        outcome = str(rec.get("outcome") or "")
        by_outcome[outcome if outcome in _SAFE_CHOICE_OUTCOMES else "other"] += 1

        src = str(rec.get("source") or "")
        by_source[src if src in _SAFE_CHOICE_SOURCES else "other"] += 1

        raw_dwell = rec.get("active_dwell_ms")
        raw_lat = rec.get("latency_ms")
        dwell_num = _safe_nonneg_num(raw_dwell)
        lat_num = _safe_nonneg_num(raw_lat)
        eff_lat = (
            int(dwell_num)
            if dwell_num is not None
            else (int(lat_num) if lat_num is not None else None)
        )
        if eff_lat is not None:
            if eff_lat <= 600_000:
                latencies.append(eff_lat)
            else:
                stale_latency_count += 1

        sim = _safe_rate(rec.get("similarity"))
        if sim is not None:
            similarities.append(sim)

    median_ms: int | None = None
    if latencies:
        s = sorted(latencies)
        mid = len(s) // 2
        median_ms = s[mid] if len(s) % 2 == 1 else round((s[mid - 1] + s[mid]) / 2)

    avg_sim = round(sum(similarities) / len(similarities), 4) if similarities else None
    return {
        "schema_version": "2.0",
        "content_mode": "stats_only",
        "total_events": len(choice_events),
        "by_outcome": by_outcome,
        "by_source": by_source,
        "median_decision_ms": median_ms,
        "stale_latency_count": stale_latency_count,
        "avg_similarity": avg_sim,
    }


def project_traces_stats_only(traces_doc: Mapping[str, Any]) -> dict[str, Any]:
    """全链路运行轨迹专用白名单投影：仅保留数值计数与比率，丢弃 recent/server/host/error 原文。"""
    sug = _as_mapping(traces_doc.get("suggestions"))
    comp = _as_mapping(traces_doc.get("compaction"))
    trunc = _as_mapping(traces_doc.get("truncation"))
    effort = _as_mapping(traces_doc.get("effort_policy"))
    mcp = _as_mapping(traces_doc.get("mcp_discovery"))
    rec = _as_mapping(traces_doc.get("recovery"))
    sch = _as_mapping(traces_doc.get("schedules"))
    rem = _as_mapping(traces_doc.get("remote_and_sandbox"))

    return {
        "schema_version": "2.0",
        "content_mode": "stats_only",
        "suggestions": {
            "shown": _safe_nonneg_int(sug.get("shown")) or 0,
            "picked": _safe_nonneg_int(sug.get("picked")) or 0,
            "rewritten": _safe_nonneg_int(sug.get("rewritten")) or 0,
            "custom": _safe_nonneg_int(sug.get("custom")) or 0,
            "ignored": _safe_nonneg_int(sug.get("ignored")) or 0,
            "adopt_rate": _safe_rate(sug.get("adopt_rate")),
            "rewrite_rate": _safe_rate(sug.get("rewrite_rate")),
            "ignore_rate": _safe_rate(sug.get("ignore_rate")),
            "avg_similarity": _safe_rate(sug.get("avg_similarity")),
        },
        "compaction": {
            "count": _safe_nonneg_int(comp.get("count")) or 0,
            "summarized_messages": _safe_nonneg_int(comp.get("summarized_messages")) or 0,
            "kept_messages": _safe_nonneg_int(comp.get("kept_messages")) or 0,
            "avg_summary_chars": _safe_nonneg_num(comp.get("avg_summary_chars")),
            "avg_duration_ms": _safe_nonneg_num(comp.get("avg_duration_ms")),
        },
        "truncation": {
            "output_filtered_count": _safe_nonneg_int(trunc.get("output_filtered_count")) or 0,
            "read_budget_capped_count": (
                _safe_nonneg_int(trunc.get("read_budget_capped_count")) or 0
            ),
            "chars_saved": _safe_nonneg_int(trunc.get("chars_saved")) or 0,
            "chars_saved_observed": _safe_nonneg_int(trunc.get("chars_saved_observed")),
            "chars_saved_missing": _safe_nonneg_int(trunc.get("chars_saved_missing")),
            "chars_saved_conflicts": _safe_nonneg_int(trunc.get("chars_saved_conflicts")),
            "reread_after_cap_count": _safe_nonneg_int(trunc.get("reread_after_cap_count")) or 0,
            "reread_after_cap_rate": _safe_rate(trunc.get("reread_after_cap_rate")),
        },
        "effort_policy": {
            "total": _safe_nonneg_int(effort.get("total")) or 0,
            "escalations": _safe_nonneg_int(effort.get("escalations")) or 0,
            "applied": _safe_nonneg_int(effort.get("applied")) or 0,
            "by_mode": {
                k: cnt
                for k in ("observe", "enforce", "off", "unknown")
                if k in _as_mapping(effort.get("by_mode"))
                and (cnt := _safe_nonneg_int(_as_mapping(effort.get("by_mode")).get(k))) is not None
            },
        },
        "mcp_discovery": {
            "searches": _safe_nonneg_int(mcp.get("searches")) or 0,
            "resolutions": _safe_nonneg_int(mcp.get("resolutions")) or 0,
            "failures": _safe_nonneg_int(mcp.get("failures")) or 0,
            "total_tools_found": _safe_nonneg_int(mcp.get("total_tools_found")) or 0,
        },
        "recovery": {
            "attempts": _safe_nonneg_int(rec.get("attempts")) or 0,
            "dangling_calls_repaired": _safe_nonneg_int(rec.get("dangling_calls_repaired")) or 0,
            "unknown_calls": _safe_nonneg_int(rec.get("unknown_calls")) or 0,
        },
        "schedules": {
            "triggered": _safe_nonneg_int(sch.get("triggered")) or 0,
            "completed": _safe_nonneg_int(sch.get("completed")) or 0,
            "skipped": _safe_nonneg_int(sch.get("skipped")) or 0,
            "failed": _safe_nonneg_int(sch.get("failed")) or 0,
            "avg_drift_ms": _safe_nonneg_num(sch.get("avg_drift_ms")),
        },
        "remote_and_sandbox": {
            "remote_connects": _safe_nonneg_int(rem.get("remote_connects")) or 0,
            "remote_failures": _safe_nonneg_int(rem.get("remote_failures")) or 0,
            "remote_avg_connect_ms": _safe_nonneg_num(rem.get("remote_avg_connect_ms")),
            "sandbox_inits": _safe_nonneg_int(rem.get("sandbox_inits")) or 0,
            "sandbox_degraded": _safe_nonneg_int(rem.get("sandbox_degraded")) or 0,
        },
    }
