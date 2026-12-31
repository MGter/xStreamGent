"""L0 统一结构化脱敏引擎（设计 0047 §4–§5）。

纯函数与无 IO 作用域对象，不访问文件系统、网络、Session 或 UI：
- 共享 L1 凭据检测（供 ``agent/output_filter.py`` 与审计/隐私代理共用，无逆向跨层依赖）；
- 单趟 Span Tokenizer + 确定性区间仲裁（L1 > URL/SSH/Email > 路径/主机/IP > PROJECT > TERM）；
- 60-bit 固定 12 位小写 RFC4648 Base32 HMAC-SHA256 局部稳定短码（``{{TYPE_abcdefghijkl}}``）；
- Project 标题提取与共享短码（``Project_abcdefghijkl`` / ``{{Project_abcdefghijkl}}``）；
- 严格 Fail-closed：碰撞、超限、超时或非法规则直接抛出 ``RedactionError``，绝不静默降级。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
import time
from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import parse_qsl, unquote, urlsplit

from xsgent.privacy_alias import ALIAS_CODE_LENGTH, ALIAS_EXACT_RE
from xsgent.privacy_identity import LocalUserPrivacyIdentity, derive_machine_alias_code

RedactProfile = Literal["standard", "strict", "none"]

# ---------- 常量与上限 ----------

MAX_DEFAULT_TEXT_BYTES = 8 * 1024 * 1024  # 8 MiB
MAX_DEFAULT_SCOPE_ENTRIES = 100_000
MAX_DEFAULT_SCOPE_MEMORY_BYTES = 16 * 1024 * 1024  # 16 MiB
DEFAULT_MAX_SCAN_MS = 2_000.0
ALIAS_HASH_CHARS = ALIAS_CODE_LENGTH  # 60 bits (RFC4648 lowercase Base32: a-z2-7)

ALIAS_PATTERN = ALIAS_EXACT_RE

# 公开文档域名白名单（仅放行 host 本身，绝不放行同 URL 内的私密 path/query/fragment）
DEFAULT_PUBLIC_DOC_HOSTS: frozenset[str] = frozenset(
    {
        "docs.python.org",
        "pypi.org",
        "github.com",
        "raw.githubusercontent.com",
        "developer.mozilla.org",
        "stackoverflow.com",
        "en.wikipedia.org",
        "datatracker.ietf.org",
        "www.rfc-editor.org",
        "learn.microsoft.com",
        "man7.org",
        "cppreference.com",
        "en.cppreference.com",
    }
)

# 通用短词黑名单：自由文本中不作为 PROJECT 子串盲替换，避免把 app 误伤为 application
_GENERIC_PROJECT_WORDS: frozenset[str] = frozenset(
    {
        "app",
        "apps",
        "src",
        "test",
        "tests",
        "tmp",
        "temp",
        "home",
        "root",
        "web",
        "api",
        "lib",
        "bin",
        "doc",
        "docs",
        "data",
        "dev",
        "main",
        "code",
        "work",
        "local",
        "build",
        "dist",
        "demo",
        "repo",
        "git",
        "project",
        "workspace",
        "server",
        "client",
        "common",
        "core",
        "utils",
        "util",
        "config",
        "scripts",
    }
)

# URL query 中视作凭据的参数名（大小写不敏感）
_SENSITIVE_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth",
        "api_key",
        "apikey",
        "key",
        "secret",
        "password",
        "passwd",
        "pwd",
        "sig",
        "signature",
        "x-amz-signature",
        "x-amz-security-token",
        "x-amz-credential",
        "session",
        "session_id",
        "jwt",
        "bearer",
    }
)


class RedactionError(ValueError):
    """脱敏引擎 Fail-closed 异常（绝不在消息中包含敏感原文）。"""

    def __init__(self, message: str, *, code: str = "PRIVACY_SCAN_FAILED") -> None:
        self.code = code
        super().__init__(message)


# ---------- 共享 L1 凭据正则（同时供 agent/output_filter.py 复用） ----------

_SECRET_KEY = (
    r"[\w.-]*(?:password|passwd|passphrase|secret|token|api[_-]?key|apikey|"
    r"access[_-]?key|private[_-]?key|key_b64|credential|cookie|session[_-]?id)[\w.-]*"
)
_RE_KEY_VALUE = re.compile(
    r"(?ix)"
    r'(?P<key>["\']?' + _SECRET_KEY + r'["\']?)'
    r"(?P<sep>\s*[=:]\s*)"
    r'(?P<quote>["\']?)'
    "(?P<value>(?!\\d+(?:[\\s\"\\',;&)}\\]]|\\\\[nr]|$))(?!\\*\\*\\*)(?!<REDACTED:)(?![=\\w.]*\\()(?!\\\\[nr])[^\\s\"\\',;&)}\\]=](?:(?!\\\\[nr])[^\\s\"\\',;&)}\\]])*)"
)
# Quoted values may contain whitespace, escaped quote characters, or delimiters.
_RE_QUOTED_SECRET = re.compile(
    rf"""(?ix)(?P<head>["']?{_SECRET_KEY}["']?\s*[=:]\s*)
    (?P<quote>["'])(?P<value>(?:\\.|(?!(?P=quote)|\\)[\s\S])*?)(?P=quote)"""
)
_RE_NUMERIC_SECRET_KV = re.compile(
    r"(?i)(?P<prefix>\b[\w.-]*(?:password|passwd|passphrase|secret|api[_-]?key|apikey|"
    r"access[_-]?key|private[_-]?key|credential)[\w.-]*\s*[=:]\s*[\"']?)"
    r"(?P<value>\d{4,})(?P<quote>[\"']?)"
)
_RE_AUTH_HEADER = re.compile(
    r"(?i)(?P<head>\b(?:proxy-)?authorization\b[\"']?\s*[:=]\s*[\"']?)"
    r"(?P<scheme>(?:bearer|basic|token|digest)\s+)?(?P<value>(?!\*\*\*)(?!<REDACTED:)[^\s\"',]+)"
)
_RE_BEARER = re.compile(r"(?i)\b(?P<head>bearer\s+)(?!\*\*\*)(?!<REDACTED:)[A-Za-z0-9._~+/=-]{8,}")
_RE_COOKIE_HEADER = re.compile(
    r"(?im)^(?P<head>\s*(?:set-)?cookie\s*:\s*)(?!\*\*\*)(?!<REDACTED:)\S.*$"
)
_RE_AWS_KEY = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_RE_URL_CREDENTIAL = re.compile(
    r"(?P<head>\b[a-zA-Z][\w+.-]*://[^\s:/@]+:)(?P<secret>[^\s@/]+)(?=@)"
)

_RE_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.S,
)
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_RE_SK_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_RE_GITHUB_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
_RE_GITLAB_TOKEN = re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")
_RE_HF_TOKEN = re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")
_RE_NPM_TOKEN = re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b")
_RE_PYPI_TOKEN = re.compile(r"\bpypi-AgEI[A-Za-z0-9_-]{20,}\b")
_RE_TAILSCALE_KEY = re.compile(r"\btskey-(?:auth|api|client)-[A-Za-z0-9_-]{10,}\b")
_RE_STRIPE_KEY = re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{16,}\b")
_RE_SLACK_TOKEN = re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")
_RE_GOOGLE_API_KEY = re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")
_RE_WEBHOOK_URL = re.compile(
    r"https?://(?:"
    r"hooks\.slack\.com/services/[A-Za-z0-9/_-]+"
    r"|(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9._-]+"
    r"|oapi\.dingtalk\.com/robot/send\?(?:(?!\\[nr])[^\s\"'<>`()\[\]{}])+"
    r"|qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?(?:(?!\\[nr])[^\s\"'<>`()\[\]{}])+"
    r"|open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/[A-Za-z0-9-]+"
    r")",
    re.I,
)
_RE_RELATIVE_URI_QUERY = re.compile(
    r"(?<![A-Za-z0-9_:])/(?:[A-Za-z0-9._~%-]+/)*[A-Za-z0-9._~%-]*\?(?:(?!\\[nr])[^\s\"'<>`()\[\]{}])+"
)

# 显式标签上下文 PII（零裸数字/时间戳/版本/SHA/UUID 误伤）
_RE_LABELED_PHONE = re.compile(
    r"(?i)(?P<head>(?:\b(?:phone|tel|telephone|mobile|cell)|电话|手机|联系电话|手机号|座机)\s*[:=：]\s*[\"']?)"
    r"(?P<value>(?!<REDACTED:)\+?\d[\d\s().-]{6,18}\d)"
)
_RE_LABELED_ADDRESS = re.compile(
    r"(?i)(?P<head>(?:\b(?:mailing\s+address|home\s+address|street\s+address|residential\s+address)|收货地址|联系地址|家庭住址|住址|籍贯|出生地)\s*[:=：]\s*[\"']?)"
    r"(?P<value>(?!<REDACTED:)[^\r\n\"';；，。]{4,160})"
)
_RE_GENERIC_LABELED_ADDRESS = re.compile(
    r"(?i)(?P<head>(?:\b(?:address|addr)|(?<![\w])地址)[\"']?\s*[:=：]\s*[\"']?)"
    r"(?P<value>(?!<REDACTED:)[^\r\n\"';；。]{4,160})"
)
_RE_NON_PHYSICAL_ADDRESS_PREFIX = re.compile(
    r"(?i)(?:\b(?:ip|ipv4|ipv6|mac|memory|mem|email|e-mail|base|return|ret|bind|listen|"
    r"host|server|wallet|contract|url|web|network|net|hardware|hw|broadcast|gateway|"
    r"loopback|remote|local|source|src|dest|destination|peer|socket|endpoint|dns|virtual|"
    r"logical|bus|port|register|stack|heap|frame|callback|target|link|node|"
    r"device|relay|proxy|redirect|origin|canonical|public|private|home|mailing|street|"
    r"residential)\s+|(?:IP|MAC|内存|邮箱|邮件|监听|绑定|钱包|合约|网络|网关|远程|本地|源|目标|设备)\s*)$"
)
_RE_PHYSICAL_ADDRESS_VALUE = re.compile(
    r"(?i)(?:"
    r"^\d{1,6}\s+[A-Za-z0-9.'-]+(?:\s+[A-Za-z0-9.'-]+){0,4}\s+"
    r"(?:st|street|ave|avenue|rd|road|ln|lane|blvd|boulevard|dr|drive|ct|court|pl|place|"
    r"way|pkwy|parkway|cir|circle|ter|terrace|sq|square|hwy|highway|trl|trail|loop|aly|alley)\b"
    r"|^(?:po\s+box|p\.o\.\s+box)\s*#?\s*\d+"
    r"|^[一-龥]{2,}(?:省|自治区|市|区|县|镇|乡)[，、\s]*[一-龥]{2,}"
    r"(?:市|区|县|镇|乡|路|街|道|巷|弄)"
    r"|^[一-龥]{2,}(?:路|街|道|巷|弄)[\s]*[0-9一二三四五六七八九十]+\s*(?:号|室|栋|幢|楼)"
    r")"
)
_RE_LABELED_ID_CARD = re.compile(
    r"(?i)(?P<head>(?:\b(?:id[_\s-]?card|national[_\s-]?id|ssn|social[_\s-]?security)|身份证号|身份证|证件号)\s*[:=：]\s*[\"']?)"
    r"(?P<value>(?!<REDACTED:)[A-Za-z0-9-]{6,22})"
)
_RE_LABELED_PASSPORT = re.compile(
    r"(?i)(?P<head>(?:\bpassport(?:\s*(?:no|num|number))?|护照号|护照)\s*[:=：]\s*[\"']?)"
    r"(?P<value>(?!<REDACTED:)[A-Za-z0-9-]{5,20})"
)


_CREDENTIAL_FIELD = re.compile(
    r"(?:^|_)(?:password|passwd|passphrase|pwd|secret|token|apikey|api_key|"
    r"access_key|private_key|key_b64|credential|authorization|cookie|session_id|client_secret)"
    r"(?:$|_)",
    re.I,
)


def normalize_field_name(key: str) -> str:
    key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()
    return re.sub(r"[^a-z0-9]+", "_", key).strip("_")


def is_sensitive_field(key: str) -> bool:
    # Arbitrary dynamic path/URL keys are data, not credential field names.
    if "/" in key or "\\" in key or len(key) > 128:
        return False
    name = normalize_field_name(key)
    # Known numeric protocol controls are not credentials.
    if name in {
        "token_count",
        "token_limit",
        "max_tokens",
        "min_tokens",
        "max_output_tokens",
        "secret_hits",
        "password_required",
        "token_type",
        "token_budget",
        "session_id",  # logical xStreamGent session identifier, not an auth credential
    }:
        return False
    return bool(_CREDENTIAL_FIELD.search(name))


def collect_credential_values(
    value: Any,
    schema_roots: Sequence[Any] = (),
) -> tuple[str, ...]:
    """Per-request known L1 values, never stored in a reversible receiver scope."""
    found: set[str] = set()
    total_chars = 0

    def add(v: Any) -> None:
        nonlocal total_chars
        if isinstance(v, str):
            # Short/common values must still be entirely masked IN their
            # credential field, but globally replacing a single digit or
            # letter corrupts unrelated IDs, schemas and usage metrics.
            if len(v) < 4 or v.startswith("<REDACTED:") or v == "***":
                return
            if v not in found:
                total_chars += len(v)
                found.add(v)
                if len(found) > 1024 or total_chars > 256 * 1024:
                    raise RedactionError("Credential scan limit exceeded", code="PRIVACY_LIMIT")
        elif isinstance(v, Mapping):
            for item in v.values():
                add(item)
        elif isinstance(v, list):
            for item in v:
                add(item)
        elif isinstance(v, int | float) and not isinstance(v, bool):
            add(str(v))

    def visit(node: Any, in_schema: bool = False) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                # Structured schema declarations are not credential values.
                if isinstance(k, str) and is_sensitive_field(k):
                    if in_schema and isinstance(v, Mapping):
                        for annotation in ("default", "example", "examples", "enum", "const"):
                            if annotation in v:
                                add(v[annotation])
                    else:
                        add(v)
                visit(v, in_schema and k not in {"default", "example", "examples", "enum", "const"})
        elif isinstance(node, list):
            for item in node:
                visit(item, in_schema)
        elif isinstance(node, str) and node.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(node)
            except (json.JSONDecodeError, RecursionError):
                return
            if isinstance(parsed, dict | list):
                visit(parsed, False)

    visit(value)
    for schema in schema_roots:
        visit(schema, True)
    return tuple(sorted(found, key=lambda v: (-len(v), v)))


def fast_redact_secrets(text: str) -> str:
    """快速 L1 凭据清洗（供 ``agent/output_filter.py`` 本地输出过滤直接复用）。"""
    if not text:
        return text
    text = _RE_QUOTED_SECRET.sub(
        lambda m: f"{m.group('head')}{m.group('quote')}***{m.group('quote')}", text
    )
    text = _RE_AUTH_HEADER.sub(
        lambda m: f"{m.group('head')}{m.group('scheme') or ''}***",
        text,
    )
    text = _RE_COOKIE_HEADER.sub(lambda m: f"{m.group('head')}***", text)
    text = _RE_BEARER.sub(lambda m: f"{m.group('head')}***", text)
    text = _RE_KEY_VALUE.sub(
        lambda m: f"{m.group('key')}{m.group('sep')}{m.group('quote')}***",
        text,
    )
    text = _RE_AWS_KEY.sub("***", text)
    return _RE_URL_CREDENTIAL.sub(lambda m: f"{m.group('head')}***", text)


# ---------- L2 / L3 正则 ----------

_RE_URL = re.compile(
    r"(?:(?<![A-Za-z0-9+.-])|(?<=GET)|(?<=POST)|(?<=PUT)|(?<=DELETE)|(?<=PATCH)|(?<=HEAD)|(?<=OPTIONS)|(?<=\\n)|(?<=\\r))"
    r"(?:https?|wss?|s?ftp|ssh|postgres(?:ql)?|mysql|redis|amqp|mongodb(?:\+srv)?)://"
    r"(?:(?!\\[nr])[^\s\"'<>`()\[\]{}])+"
)
_RE_WRITER_HOST = re.compile(r"\b(tui|web|cli)@([^:\s\"']+):(\d+)\b")
_RE_SSH_TARGET = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"([A-Za-z_][A-Za-z0-9._-]{0,31})@"
    r"(\d{1,3}(?:\.\d{1,3}){3}|[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9-]+)*\.(?:internal|local|corp|lan|intranet|home\.arpa)|[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)"
    r"(?::(\d{1,5}))?"
    r"(?!(?:\.[A-Za-z0-9]|[A-Za-z0-9_]))",
    re.I,
)
_RE_EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]{1,64})@"
    r"((?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24})"
    r"(?![A-Za-z0-9._%+-])"
)
_RE_INTERNAL_DOMAIN = re.compile(
    r"\b[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
    r"\.(?:internal|local|localdomain|corp|lan|intranet|home\.arpa|ts\.net)\b",
    re.I,
)
_RE_HOSTNAME_CONFIG = re.compile(
    r"(?i)\bHostName\s+([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)"
    r"(?=$|[\s\"'`,;:\)\]\}])"
)
_RE_FQDN_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_@/-])"
    r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
    r"\.[A-Za-z]{2,24})"
    r"(?![A-Za-z0-9_.-])"
)
_RE_SSH_FINGERPRINT = re.compile(
    r"\b(?P<algo>SHA256:|MD5:)(?P<fp>[A-Za-z0-9+/]{43}=?|(?:[0-9A-Fa-f]{2}:){15}[0-9A-Fa-f]{2})\b"
)
_RE_SSH_PUBLIC_KEY = re.compile(
    r"\b(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)"
    r"|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)"
    r"\s+(?P<blob>AAAA[A-Za-z0-9+/]{32,}={0,2})(?=$|[\s\"'`,;)\]\}])"
)
_RE_MAC_ADDRESS = re.compile(
    r"(?<![A-Fa-f0-9:-])(?:(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}|(?:[0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2})(?![A-Fa-f0-9:-])"
)
_RE_IPV4_MAPPED_IPV6 = re.compile(
    r"(?<![A-Za-z0-9_:.])(::ffff:(\d{1,3}(?:\.\d{1,3}){3}))(?![A-Za-z0-9_:.])",
    re.I,
)
_RE_IPV4_CIDR = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(\d{1,3}(?:\.\d{1,3}){3})"
    r"(?:(?=/(\d{1,2})(?![A-Za-z0-9_]))|(?=\.(\d{1,5})(?!(?:\.\d|[A-Za-z0-9_])))|(?!(?:\.\d|[A-Za-z0-9_])))"
)
_RE_IPV6 = re.compile(
    r"(?<![A-Za-z0-9_:.])"
    r"(?:(?:[A-Fa-f0-9]{1,4}:){2,7}[A-Fa-f0-9]{1,4}"
    r"|(?:[A-Fa-f0-9]{1,4}:){1,6}:(?:[A-Fa-f0-9]{1,4}:){0,5}[A-Fa-f0-9]{0,4}"
    r"|::[A-Fa-f0-9]{1,4}(?::[A-Fa-f0-9]{1,4}){0,5}"
    r"|fe80:[A-Fa-f0-9:]+|fc[0-9a-f]{2}:[A-Fa-f0-9:]+|fd[0-9a-f]{2}:[A-Fa-f0-9:]+)"
    r"(?![A-Za-z0-9_:.])",
    re.I,
)
_RE_UNIX_USER_PATH = re.compile(
    r"(/(?:Users|home)/)((?:(?!\.\.\.)[\w.-]){1,64})(?=/|$|\.\.\.|[\s\"'`,;:，。；：！？）])"
)
_RE_WIN_USER_PATH = re.compile(
    r"([A-Za-z]:\\{1,2}Users\\{1,2})"
    r"((?:(?!\.\.\.)[\w. -]){1,64}(?=\\)"
    r"|(?:(?!\.\.\.)[\w.-]){1,64}(?=$|\.\.\.|[\s\"'`,;:，。；：！？）]))",
    re.I,
)
_RE_UNC_PATH = re.compile(r"(\\\\[A-Za-z0-9._-]+\\[A-Za-z0-9$._-]+(?:\\[^\s\"'`,;:<>|*?]+)*)")
_RE_VERSION_PREFIX = re.compile(r"(?:^|[\s(\[=:/-])v$", re.I)


# ---------- Project 标题提取（严格对齐前端 util.js:pathBaseName） ----------


def path_base_name(path: str | None) -> str:
    """路径最后一段，兼容 POSIX/Windows/UNC 分隔符；末尾分隔符忽略，根路径返回空串。

    绝不对远端路径调用本机 ``Path.resolve()``。
    """
    if not path:
        return ""
    text = str(path).strip().rstrip("/\\")
    if not text:
        return ""
    # Windows 仅盘符如 "C:" 视作根路径
    if re.fullmatch(r"[A-Za-z]:", text):
        return ""
    parts = re.split(r"[\\/]", text)
    return parts[-1] if parts else ""


def project_title_from_workspace(
    place: str | None,
    remote: str | None = None,
    explicit_title: str | None = None,
) -> str:
    """提取工作区对应的 Project 展示标题（设计 0047 §4.2）。

    - 优先使用 ``explicit_title``；
    - 否则按 POSIX/Windows/UNC/远端路径语义取最后一段 basename；
    - 远端前缀（如 ``user@host``）交由 HOST/USER 通道单独识别，不混入纯项目名。
    """
    if explicit_title and explicit_title.strip():
        return explicit_title.strip()
    if not place:
        return ""
    raw_place = str(place).strip()
    # 若 place 本身带 remote 前缀（如 "devbox:/home/demo/OrchidDemo"），剥离 host 前缀再取 basename
    if remote and raw_place.startswith(f"{remote}:"):
        raw_place = raw_place[len(remote) + 1 :]
    elif ":" in raw_place and not re.match(r"^[A-Za-z]:[\\/]", raw_place):
        _, _, tail = raw_place.partition(":")
        if tail.startswith(("/", "\\", "~")):
            raw_place = tail
    return path_base_name(raw_place)


def is_safe_free_text_project_title(title: str) -> bool:
    """判断项目标题是否允许在自由文本中做边界匹配（排除单字与通用短词）。"""
    cleaned = title.strip()
    if len(cleaned) < 2:
        return False
    return cleaned.lower() not in _GENERIC_PROJECT_WORDS


# ---------- 数据模型 ----------


@dataclass(frozen=True, slots=True)
class CustomTermRule:
    """单条自定义字面量关键词规则。"""

    term: str
    rule_id: str = ""
    case_sensitive: bool = False
    word_boundary: bool = False
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class CustomRegexRule:
    """受限遗留正则规则（默认不可逆）。"""

    pattern: re.Pattern[str]
    kind: str = "custom_regex"
    rule_id: str = ""
    reversible: bool = False


@dataclass(frozen=True, slots=True)
class Span:
    """单个候选脱敏区间（Unicode code point 偏移，不向 repr 泄露原值）。"""

    start: int
    end: int
    kind: str
    priority: int
    reversible: bool
    source: str
    alias_category: str = ""
    canonical_value: str | None = None
    replacement: str | None = None

    def __repr__(self) -> str:
        return (
            f"Span(start={self.start}, end={self.end}, kind={self.kind!r}, "
            f"priority={self.priority}, reversible={self.reversible}, source={self.source!r})"
        )


@dataclass(frozen=True, slots=True)
class SafeSegment:
    """脱敏后输出的分段（携带可信内部来源，供安全预览与幂等重投影使用）。"""

    kind: Literal["literal", "alias", "irreversible"]
    text: str
    category: str = ""
    source: str = ""
    orig_start: int = 0
    orig_end: int = 0
    red_start: int = 0
    red_end: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "category": self.category,
            "source": self.source,
            "orig_start": self.orig_start,
            "orig_end": self.orig_end,
            "red_start": self.red_start,
            "red_end": self.red_end,
        }


@dataclass(frozen=True, slots=True)
class RedactionResult:
    """单次脱敏结果（绝不暴露敏感原文或密钥）。"""

    text: str
    segments: tuple[SafeSegment, ...]
    counts: Mapping[str, int]
    status: str = "ok"
    issued_aliases: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class RedactionPolicySnapshot:
    """不可变脱敏策略快照。"""

    profile: RedactProfile = "strict"
    mask_secrets: bool = True
    mask_project_titles: bool = True
    mask_paths: bool = True
    mask_hosts: bool = True
    mask_ips: bool = True
    mask_users: bool = True
    mask_emails: bool = True
    mask_urls: bool = True
    mask_custom_terms: bool = True
    mask_private_ipv4: bool | None = None
    mask_private_ipv6: bool | None = None
    mask_link_local: bool | None = None
    mask_cgnat: bool | None = None
    mask_ssh_identities: bool = False
    mask_macs: bool = False
    mask_labeled_pii: bool = True
    preserve_url_structure: bool = False
    expand_custom_fqdn: bool = False  # Strict sharing only, never live tool-path masking.

    @property
    def effective_mask_private_ipv4(self) -> bool:
        return self.mask_ips and (
            True if self.mask_private_ipv4 is None else self.mask_private_ipv4
        )

    @property
    def effective_mask_private_ipv6(self) -> bool:
        return self.mask_ips and (
            True if self.mask_private_ipv6 is None else self.mask_private_ipv6
        )

    @property
    def effective_mask_link_local(self) -> bool:
        return self.mask_ips and (True if self.mask_link_local is None else self.mask_link_local)

    @property
    def effective_mask_cgnat(self) -> bool:
        return self.mask_ips and (True if self.mask_cgnat is None else self.mask_cgnat)

    workspaces: tuple[str, ...] = field(default=(), repr=False)
    project_titles: tuple[str, ...] = field(default=(), repr=False)
    home_dir: str = field(default="", repr=False)
    custom_terms: tuple[CustomTermRule, ...] = field(default=(), repr=False)
    custom_regexes: tuple[CustomRegexRule, ...] = field(default=(), repr=False)
    public_doc_hosts: frozenset[str] = DEFAULT_PUBLIC_DOC_HOSTS
    max_text_bytes: int = MAX_DEFAULT_TEXT_BYTES
    max_scan_ms: float = DEFAULT_MAX_SCAN_MS
    revision: str = ""
    secret_values: tuple[str, ...] = field(default=(), repr=False)


# ---------- 长度前缀编码与局部稳定作用域 ----------


def _lp(value: str) -> bytes:
    encoded = value.encode("utf-8")
    return len(encoded).to_bytes(4, "big") + encoded


def derive_short_code(
    key: bytes,
    *,
    version: str,
    purpose: str,
    scope_id: str,
    category: str,
    value: str,
) -> str:
    """派生固定 12 位小写 RFC4648 Base32 短码（60 bits，HMAC-SHA256）。"""
    if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
        raise RedactionError("Invalid HMAC key material", code="PRIVACY_SCOPE_INVALID")
    payload = _lp(version) + _lp(purpose) + _lp(scope_id) + _lp(category.upper()) + _lp(value)
    digest = hmac.new(bytes(key), payload, hashlib.sha256).digest()
    # 取前 8 字节（64 bits）做 RFC4648 Base32 编码并截取前 12 字符（60 bits）
    return base64.b32encode(digest[:8]).decode("ascii").lower()[:ALIAS_HASH_CHARS]


class RedactionScope:
    """有界、线程安全的局部稳定别名作用域（仅内存，绝不存 L1 凭据）。"""

    def __init__(
        self,
        *,
        key: bytes | None = None,
        identity: LocalUserPrivacyIdentity | None = None,
        version: str = "v1",
        purpose: str = "audit",
        scope_id: str = "ephemeral",
        max_entries: int = MAX_DEFAULT_SCOPE_ENTRIES,
        max_memory_bytes: int = MAX_DEFAULT_SCOPE_MEMORY_BYTES,
    ) -> None:
        self._identity: LocalUserPrivacyIdentity | None = identity
        if identity is not None:
            self._key = bytes(identity.key)
        else:
            self._key = bytes(key) if key is not None else secrets.token_bytes(32)
        if len(self._key) < 16:
            raise RedactionError(
                "Scope key must be at least 16 bytes", code="PRIVACY_SCOPE_INVALID"
            )
        self.version = version
        self.purpose = purpose
        self.scope_id = scope_id
        self.max_entries = max(1, int(max_entries))
        self.max_memory_bytes = max(1024, int(max_memory_bytes))
        self._lock = threading.Lock()
        # (category, raw_value) -> formatted alias
        self._forward: dict[tuple[str, str], str] = {}
        # formatted alias -> (category, raw_value)
        self._reverse: dict[str, tuple[str, str]] = {}
        # formatted alias -> canonical derivation value (for canonical-entity collision checks)
        self._reverse_canonical: dict[str, str] = {}
        self._memory_bytes = 0

    def __repr__(self) -> str:
        with self._lock:
            count = len(self._reverse)
        return (
            f"RedactionScope(purpose={self.purpose!r}, scope_id={self.scope_id!r}, entries={count})"
        )

    def clear(self) -> None:
        """清空当前作用域的内存映射。"""
        with self._lock:
            self._forward.clear()
            self._reverse.clear()
            self._reverse_canonical.clear()
            self._memory_bytes = 0

    def entry_count(self) -> int:
        with self._lock:
            return len(self._reverse)

    def distinct_counts_by_category(self) -> dict[str, int]:
        """仅返回安全类别计数（绝不返回原值或 L1 统计）。"""
        with self._lock:
            counts: dict[str, int] = {}
            for cat, _ in self._reverse.values():
                counts[cat] = counts.get(cat, 0) + 1
            return counts

    def _derive_code(self, category: str, derivation_value: str) -> str:
        if self._identity is not None:
            return derive_machine_alias_code(self._identity, category.upper(), derivation_value)
        return derive_short_code(
            self._key,
            version=self.version,
            purpose=self.purpose,
            scope_id=self.scope_id,
            category=category,
            value=derivation_value,
        )

    def format_alias(self, category: str, code: str, *, free_text: bool = True) -> str:
        cat = category.upper()
        if cat == "PROJECT":
            return f"{{{{Project_{code}}}}}" if free_text else f"Project_{code}"
        return f"{{{{{cat}_{code}}}}}"

    def alias_for(
        self,
        category: str,
        raw_value: str,
        *,
        canonical_value: str | None = None,
        free_text: bool = True,
        reversible: bool = True,
    ) -> str:
        """为可恢复实体分配局部稳定短码；发现不同原值同短码时立即 Fail-closed。"""
        cat = category.upper()
        if cat in ("SECRET", "CREDENTIAL", "L1"):
            raise RedactionError(
                "L1 secrets cannot enter alias scope", code="PRIVACY_SCOPE_INVALID"
            )
        derivation_val = canonical_value if canonical_value is not None else raw_value
        # 仅 DNS HOST 允许大小写归一化；路径、邮箱 local-part、用户名、自定义词保持精确原文
        if cat == "HOST" and canonical_value is None:
            derivation_val = raw_value.lower()
        code = self._derive_code(cat, derivation_val)
        formatted = self.format_alias(cat, code, free_text=free_text)

        if not reversible:
            return formatted

        fwd_key = (cat, raw_value)
        with self._lock:
            existing = self._forward.get(fwd_key)
            if existing is not None:
                if cat == "PROJECT":
                    return formatted
                return existing
            # 检查不同规范实体映射到同一别名（等价格式共享同一短码，真正碰撞严格 fail-closed）
            prev = self._reverse.get(formatted)
            if prev is not None:
                prev_cat, prev_raw = prev
                prev_canon = self._reverse_canonical.get(formatted, prev_raw)
                same_entity = prev_cat == cat and (
                    prev_raw == raw_value or prev_canon == derivation_val
                )
                if same_entity:
                    self._forward[fwd_key] = formatted
                    return formatted
                raise RedactionError(
                    "Alias collision detected in scope; aborting without merging",
                    code="PRIVACY_SCOPE_INVALID",
                )
            # 容量与内存上限检查（不静默淘汰仍在被引用的映射）
            added_bytes = len(raw_value.encode("utf-8")) + len(formatted.encode("utf-8")) + 64
            if len(self._reverse) >= self.max_entries or (
                self._memory_bytes + added_bytes > self.max_memory_bytes
            ):
                raise RedactionError(
                    "Redaction scope memory or entry limit exceeded",
                    code="PRIVACY_LIMIT",
                )
            self._forward[fwd_key] = formatted
            self._reverse[formatted] = (cat, raw_value)
            self._reverse_canonical[formatted] = derivation_val
            # Project 同时支持 {{Project_xxx}} 与 Project_xxx 精确查找
            if cat == "PROJECT":
                alt = self.format_alias(cat, code, free_text=not free_text)
                if alt not in self._reverse:
                    self._reverse[alt] = (cat, raw_value)
                    self._reverse_canonical[alt] = derivation_val
            self._memory_bytes += added_bytes
            return formatted

    def resolve_exact(
        self,
        alias: str,
        *,
        issued_aliases: AbstractSet[str] | None = None,
        allowed_kinds: AbstractSet[str] | None = None,
    ) -> str | None:
        """仅按已签发映射精确还原；绝不反向枚举或猜测。"""
        if not alias:
            return None
        if issued_aliases is not None and alias not in issued_aliases:
            return None
        with self._lock:
            entry = self._reverse.get(alias)
        if entry is None:
            return None
        cat, raw = entry
        if allowed_kinds is not None and cat not in allowed_kinds:
            return None
        return raw

    def category_of(self, alias: str) -> str | None:
        with self._lock:
            entry = self._reverse.get(alias)
        return entry[0] if entry is not None else None


# ---------- 辅助校验函数 ----------


def _parse_ipv4_octets(ip: str) -> tuple[int, int, int, int] | None:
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
    a, b, c, d = octets
    if a == 127 or (a, b, c, d) == (0, 0, 0, 0):
        return True
    return (a, b, c) in ((192, 0, 2), (198, 51, 100), (203, 0, 113))


def _is_private_ipv4(octets: tuple[int, int, int, int]) -> bool:
    a, b, _, _ = octets
    return a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)


def _is_link_local_ipv4(octets: tuple[int, int, int, int]) -> bool:
    return octets[0] == 169 and octets[1] == 254


def _is_cgnat_ipv4(octets: tuple[int, int, int, int]) -> bool:
    return octets[0] == 100 and 64 <= octets[1] <= 127


def _should_mask_ipv4(
    octets: tuple[int, int, int, int], policy: RedactionPolicySnapshot
) -> str | None:
    """返回需要脱敏的 IPv4 kind，返回 None 表示按策略保留。"""
    if not policy.mask_ips or _is_preserved_ipv4(octets):
        return None
    if _is_private_ipv4(octets):
        return "private_ip" if policy.effective_mask_private_ipv4 else None
    if _is_link_local_ipv4(octets):
        return "private_ip" if policy.effective_mask_link_local else None
    if _is_cgnat_ipv4(octets):
        return "private_ip" if policy.effective_mask_cgnat else None
    return "public_ip"


def _is_preserved_ipv6(addr: ipaddress.IPv6Address) -> bool:
    return addr.is_loopback or addr.is_unspecified or addr in ipaddress.IPv6Network("2001:db8::/32")


def _should_mask_ipv6(addr: ipaddress.IPv6Address, policy: RedactionPolicySnapshot) -> bool:
    if not policy.mask_ips or _is_preserved_ipv6(addr):
        return False
    if addr.is_link_local:
        return policy.effective_mask_link_local
    if addr in ipaddress.IPv6Network("fc00::/7"):
        return policy.effective_mask_private_ipv6
    return True


def classify_mac_address(mac: str) -> tuple[str, str]:
    """按 IEEE 802 首字节 I/G 与 U/L 位分类 MAC，并返回 (canonical_colon_mac, mac_class)。"""
    canon = mac.strip().lower().replace("-", ":")
    if canon == "00:00:00:00:00:00":
        return canon, "unspecified"
    if canon == "ff:ff:ff:ff:ff:ff":
        return canon, "broadcast"
    if canon.startswith("01:80:c2:"):
        return canon, "ieee_link_local_multicast"
    first_byte = int(canon[:2], 16)
    is_multicast = bool(first_byte & 0x01)
    is_local = bool(first_byte & 0x02)
    if is_multicast:
        return canon, "multicast"
    return canon, ("local_unicast" if is_local else "global_unicast")


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise RedactionError("Redaction scan exceeded time budget", code="PRIVACY_SCAN_FAILED")


# ---------- Span 收集器 ----------


def _collect_l1_spans(
    text: str, deadline: float | None, secret_values: tuple[str, ...] = ()
) -> list[Span]:
    """收集所有 L1 不可逆凭据区间（优先级 100）。"""
    spans: list[Span] = []

    def _add(start: int, end: int, kind: str, replacement: str, *, priority: int = 100) -> None:
        if end > start:
            if len(spans) >= 8192:
                raise RedactionError("Credential span limit exceeded", code="PRIVACY_LIMIT")
            if len(spans) % 128 == 0:
                _check_deadline(deadline)
            spans.append(
                Span(
                    start=start,
                    end=end,
                    kind=kind,
                    priority=priority,
                    reversible=False,
                    source="builtin",
                    replacement=replacement,
                )
            )

    for kind, pattern, repl in (
        ("private_key", _RE_PRIVATE_KEY, "<REDACTED:private_key>"),
        ("jwt", _RE_JWT, "<REDACTED:jwt>"),
        ("api_key_sk", _RE_SK_KEY, "<REDACTED:api_key_sk>"),
        ("github_token", _RE_GITHUB_TOKEN, "<REDACTED:github_token>"),
        ("gitlab_token", _RE_GITLAB_TOKEN, "<REDACTED:gitlab_token>"),
        ("hf_token", _RE_HF_TOKEN, "<REDACTED:hf_token>"),
        ("npm_token", _RE_NPM_TOKEN, "<REDACTED:npm_token>"),
        ("pypi_token", _RE_PYPI_TOKEN, "<REDACTED:pypi_token>"),
        ("tailscale_key", _RE_TAILSCALE_KEY, "<REDACTED:tailscale_key>"),
        ("stripe_key", _RE_STRIPE_KEY, "<REDACTED:stripe_key>"),
        ("slack_token", _RE_SLACK_TOKEN, "<REDACTED:slack_token>"),
        ("google_api_key", _RE_GOOGLE_API_KEY, "<REDACTED:google_api_key>"),
        ("aws_key", _RE_AWS_KEY, "<REDACTED:aws_key>"),
        ("webhook_url", _RE_WEBHOOK_URL, "<REDACTED:webhook_url>"),
    ):
        _check_deadline(deadline)
        for m in pattern.finditer(text):
            _add(m.start(), m.end(), kind, repl, priority=101 if kind == "webhook_url" else 100)

    _check_deadline(deadline)
    for m in _RE_AUTH_HEADER.finditer(text):
        val_start = m.start("value")
        val_end = m.end("value")
        scheme = (m.group("scheme") or "").strip().lower()
        _add(
            val_start,
            val_end,
            "auth_header",
            "<REDACTED:bearer_token>" if scheme == "bearer" else "<REDACTED:secret>",
        )

    for m in _RE_COOKIE_HEADER.finditer(text):
        val_start = m.end("head")
        val_end = m.end()
        _add(val_start, val_end, "cookie_header", "<REDACTED:cookie>")

    for m in _RE_BEARER.finditer(text):
        val_start = m.end("head")
        val_end = m.end()
        _add(val_start, val_end, "bearer", "<REDACTED:bearer_token>")

    for m in _RE_QUOTED_SECRET.finditer(text):
        if (
            m.group("value")
            and m.group("value") != "***"
            and not m.group("value").startswith("<REDACTED:")
        ):
            _add(m.start("value"), m.end("value"), "secret_kv", "<REDACTED:secret>")

    for value in secret_values:
        _check_deadline(deadline)
        if value:
            for match in re.finditer(re.escape(value), text):
                _add(match.start(), match.end(), "secret", "<REDACTED:secret>")

    for m in _RE_KEY_VALUE.finditer(text):
        val_start = m.start("value")
        val_end = m.end("value")
        _add(val_start, val_end, "secret_kv", "<REDACTED:secret>")

    for m in _RE_NUMERIC_SECRET_KV.finditer(text):
        field_name = re.split(r"[=:]", m.group("prefix"), maxsplit=1)[0].strip()
        if not is_sensitive_field(field_name):
            continue
        val_start = m.start("value")
        val_end = m.end("value")
        _add(val_start, val_end, "secret_kv", "<REDACTED:secret>")

    for m in _RE_URL_CREDENTIAL.finditer(text):
        _add(m.start("secret"), m.end("secret"), "url_credential", "<REDACTED:url_password>")

    for m in _RE_RELATIVE_URI_QUERY.finditer(text):
        _check_deadline(deadline)
        raw_uri = m.group(0).rstrip(".,;:!?")
        if not raw_uri or "?" not in raw_uri:
            continue
        query_str = raw_uri.split("?", 1)[1].split("#", 1)[0]
        if any(
            unquote(k).strip().lower() in _SENSITIVE_QUERY_KEYS
            for k, _ in parse_qsl(query_str, keep_blank_values=True)
        ):
            _add(m.start(), m.start() + len(raw_uri), "url_secret_query", "<REDACTED:url_secret>")

    return spans


def _collect_labeled_pii_spans(
    text: str,
    policy: RedactionPolicySnapshot,
    deadline: float | None,
) -> list[Span]:
    """收集显式标签上下文 PII（phone/address/id_card/passport），零裸数字误伤。"""
    if not policy.mask_labeled_pii:
        return []
    spans: list[Span] = []
    for kind, pattern, repl in (
        ("phone", _RE_LABELED_PHONE, "<REDACTED:phone>"),
        ("address", _RE_LABELED_ADDRESS, "<REDACTED:address>"),
        ("id_card", _RE_LABELED_ID_CARD, "<REDACTED:id_card>"),
        ("passport", _RE_LABELED_PASSPORT, "<REDACTED:passport>"),
    ):
        _check_deadline(deadline)
        for m in pattern.finditer(text):
            val = m.group("value").strip()
            if not val:
                continue
            start = m.start("value")
            end = start + len(m.group("value").rstrip())
            if end > start:
                spans.append(
                    Span(
                        start=start,
                        end=end,
                        kind=kind,
                        priority=95,
                        reversible=False,
                        source="builtin",
                        replacement=repl,
                    )
                )
    _check_deadline(deadline)
    for m in _RE_GENERIC_LABELED_ADDRESS.finditer(text):
        prefix_ctx = text[max(0, m.start("head") - 24) : m.start("head")]
        if _RE_NON_PHYSICAL_ADDRESS_PREFIX.search(prefix_ctx):
            continue
        val = m.group("value").strip()
        if not val or not _RE_PHYSICAL_ADDRESS_VALUE.search(val):
            continue
        start = m.start("value")
        end = start + len(m.group("value").rstrip())
        if end > start:
            spans.append(
                Span(
                    start=start,
                    end=end,
                    kind="address",
                    priority=95,
                    reversible=False,
                    source="builtin",
                    replacement="<REDACTED:address>",
                )
            )
    return spans


def _collect_url_spans(
    text: str,
    policy: RedactionPolicySnapshot,
    deadline: float | None,
) -> list[Span]:
    """解析复合 URL（优先级 80/100）：处理凭据、重复 query、百分号编码与公开文档白名单。"""
    spans: list[Span] = []
    if not policy.mask_urls and not policy.mask_secrets:
        return spans

    for m in _RE_URL.finditer(text):
        _check_deadline(deadline)
        raw_url = m.group(0)
        # 剥离尾随常见标点
        stripped = raw_url.rstrip(".,;:!?")
        if not stripped:
            continue
        url_start = m.start()
        url_end = url_start + len(stripped)

        try:
            parsed = urlsplit(stripped)
        except ValueError:
            # 无法安全解析的畸形 URL 保守整体不可逆遮盖
            spans.append(
                Span(
                    start=url_start,
                    end=url_end,
                    kind="url",
                    priority=100,
                    reversible=False,
                    source="builtin",
                    replacement="<REDACTED:url>",
                )
            )
            continue

        # 1. URL 中含 user:pass 凭据 → 凭据部分走 L1 不可逆，同时若非公开域名则整体或主机脱敏
        has_userinfo_pass = parsed.password is not None
        has_sensitive_query = False
        if parsed.query:
            for k, _ in parse_qsl(parsed.query, keep_blank_values=True):
                if unquote(k).strip().lower() in _SENSITIVE_QUERY_KEYS:
                    has_sensitive_query = True
                    break

        host = (parsed.hostname or "").lower()
        is_public_doc = host in policy.public_doc_hosts

        if has_userinfo_pass or has_sensitive_query:
            # 内嵌 L1 凭据：整个含凭据的 URL 保守单向不可逆遮盖（防止百分号编码/重复参数漏出）
            spans.append(
                Span(
                    start=url_start,
                    end=url_end,
                    kind="url_credential" if has_userinfo_pass else "url_secret_query",
                    priority=100,
                    reversible=False,
                    source="builtin",
                    replacement=(
                        "<REDACTED:url_password>" if has_userinfo_pass else "<REDACTED:url_secret>"
                    ),
                )
            )
            continue

        if not policy.mask_urls:
            continue

        # Userinfo without a password still carries a private user identity.
        # Locate it separately from the host, even if the host is preserved.
        if (
            (is_public_doc or policy.preserve_url_structure)
            and policy.mask_users
            and parsed.username
        ):
            auth_start = stripped.find("://") + 3
            authority = stripped[auth_start:].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
            userinfo, sep, _ = authority.rpartition("@")
            if sep and userinfo:
                spans.append(
                    Span(
                        start=url_start + auth_start,
                        end=url_start + auth_start + len(userinfo),
                        kind="username",
                        priority=80,
                        reversible=True,
                        source="builtin",
                        alias_category="USER",
                    )
                )

        if is_public_doc:
            # 公开文档域名仅放行 host 本身；若 path/query/fragment 含自定义词或可疑私密片段，
            # 交由后续扫描器或单独遮盖非 host 部分；纯公开文档链接放行。
            continue

        if policy.preserve_url_structure and parsed.hostname:
            # 在线模式保留 URL 骨架（scheme/port/path/非敏感 query），仅脱敏 host 部分
            raw_host = parsed.hostname
            scheme_sep = stripped.find("://")
            if scheme_sep != -1:
                auth_start = scheme_sep + 3
                authority = stripped[auth_start:].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
                host_rel = authority.lower().find(raw_host.lower(), authority.rfind("@") + 1)
                if host_rel != -1:
                    h_start = url_start + auth_start + host_rel
                    h_end = h_start + len(raw_host)
                    host_cat = "HOST"
                    canon_host: str | None = raw_host.lower()
                    octets = _parse_ipv4_octets(raw_host)
                    if octets is not None:
                        if _should_mask_ipv4(octets, policy) is None:
                            continue
                        host_cat = "IPV4"
                        canon_host = raw_host
                    else:
                        try:
                            v6_addr = ipaddress.IPv6Address(raw_host)
                        except ValueError:
                            v6_addr = None
                        if v6_addr is not None:
                            if not _should_mask_ipv6(v6_addr, policy):
                                continue
                            host_cat = "IPV6"
                            canon_host = v6_addr.compressed
                    spans.append(
                        Span(
                            start=h_start,
                            end=h_end,
                            kind="url",
                            priority=80,
                            reversible=True,
                            source="builtin",
                            alias_category=host_cat,
                            canonical_value=canon_host,
                        )
                    )
                    continue

        # 严格审计/非结构保留模式：非公开文档 URL 整体作为可恢复 URL 别名
        spans.append(
            Span(
                start=url_start,
                end=url_end,
                kind="url",
                priority=80,
                reversible=True,
                source="builtin",
                alias_category="URL",
            )
        )
    return spans


def _collect_composite_and_infra_spans(
    text: str,
    policy: RedactionPolicySnapshot,
    deadline: float | None,
) -> list[Span]:
    """收集 L2/L3 区间：SSH、Email、Workspace、Home、User 路径、UNC、Host、IPv4/IPv6。"""
    spans: list[Span] = []

    # 1. Writer host (tui@host:1234) — 优先于普通 email/ssh，保护 host 部分
    if policy.mask_hosts:
        for m in _RE_WRITER_HOST.finditer(text):
            _check_deadline(deadline)
            host_start, host_end = m.start(2), m.end(2)
            spans.append(
                Span(
                    start=host_start,
                    end=host_end,
                    kind="host",
                    priority=82,
                    reversible=True,
                    source="builtin",
                    alias_category="HOST",
                )
            )

    # 2. SSH target (user@ip[:port] / user@host[:port])：拆分为 USER + HOST/IPV4
    ssh_target_ranges: list[tuple[int, int]] = []
    if policy.mask_hosts or policy.mask_ips or policy.mask_users:
        for m in _RE_SSH_TARGET.finditer(text):
            _check_deadline(deadline)
            # 避免匹配 writer host (tui/web/cli@...)
            if m.group(1).lower() in ("tui", "web", "cli") and m.group(3):
                continue
            host_part = m.group(2)
            has_port = bool(m.group(3))
            is_ipv4_host = bool(re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host_part))
            if is_ipv4_host:
                octets = _parse_ipv4_octets(host_part)
                if octets is None or _is_preserved_ipv4(octets):
                    continue
            else:
                octets = None
            if not is_ipv4_host and not has_port:
                before = text[max(0, m.start() - 24) : m.start()]
                ssh_ctx = r"(?:\b(?:ssh|scp|sftp|rsync)\s+(?:-[A-Za-z0-9]+\s+)*|ssh://)$"
                if not re.search(ssh_ctx, before, re.I):
                    continue
            ssh_target_ranges.append((m.start(), m.end()))
            if policy.mask_users:
                spans.append(
                    Span(
                        start=m.start(1),
                        end=m.end(1),
                        kind="ssh_target",
                        priority=81,
                        reversible=True,
                        source="builtin",
                        alias_category="USER",
                    )
                )
            if is_ipv4_host and octets is not None:
                ip_kind = _should_mask_ipv4(octets, policy)
                if ip_kind is not None:
                    spans.append(
                        Span(
                            start=m.start(2),
                            end=m.end(2),
                            kind=ip_kind,
                            priority=81,
                            reversible=True,
                            source="builtin",
                            alias_category="IPV4",
                        )
                    )
            elif not is_ipv4_host and policy.mask_hosts:
                spans.append(
                    Span(
                        start=m.start(2),
                        end=m.end(2),
                        kind="ssh_target",
                        priority=81,
                        reversible=True,
                        source="builtin",
                        alias_category="HOST",
                        canonical_value=host_part.lower(),
                    )
                )

    # 3. Email（优先级 80，高于内部域名 60，根治 demo@corp.internal 被拆分泄露 local-part 的问题）
    if policy.mask_emails:
        for m in _RE_EMAIL.finditer(text):
            _check_deadline(deadline)
            # 排除已拆分的 SSH target，避免 user@host:port 触发 overlap 折叠
            if any(s <= m.start() and m.end() <= e for s, e in ssh_target_ranges):
                continue
            # 排除 git@github.com:org/repo 等 Git SSH 简写
            if m.group(1).lower() == "git" and m.end() < len(text) and text[m.end()] == ":":
                continue
            spans.append(
                Span(
                    start=m.start(),
                    end=m.end(),
                    kind="email",
                    priority=80,
                    reversible=True,
                    source="builtin",
                    alias_category="EMAIL",
                )
            )

    # 4. 已注册工作区路径（优先级 68，最长优先，高于 PROJECT 40 与 USER 62）
    if policy.mask_paths and policy.workspaces:
        sorted_ws = sorted(
            {w.rstrip("/\\") for w in policy.workspaces if w and w.rstrip("/\\")},
            key=len,
            reverse=True,
        )
        for ws in sorted_ws:
            _check_deadline(deadline)
            escaped = re.escape(ws)
            ws_re = re.compile(rf"{escaped}(?=$|[/\\:\s\"'`,;)\]}}])")
            for m in ws_re.finditer(text):
                spans.append(
                    Span(
                        start=m.start(),
                        end=m.end(),
                        kind="workspace",
                        priority=68,
                        reversible=True,
                        source="builtin",
                        alias_category="WORKSPACE",
                    )
                )

    # 5. $HOME 目录（优先级 65）
    if policy.mask_paths and policy.home_dir:
        home_norm = policy.home_dir.rstrip("/\\")
        if len(home_norm) >= 2:
            home_re = re.compile(rf"{re.escape(home_norm)}(?=$|[/\\:\s\"'`,;)\]}}])")
            for m in home_re.finditer(text):
                spans.append(
                    Span(
                        start=m.start(),
                        end=m.end(),
                        kind="home",
                        priority=65,
                        reversible=True,
                        source="builtin",
                        alias_category="HOME",
                    )
                )

    # 6. Windows UNC 路径（优先级 64）
    if policy.mask_paths:
        for m in _RE_UNC_PATH.finditer(text):
            _check_deadline(deadline)
            spans.append(
                Span(
                    start=m.start(),
                    end=m.end(),
                    kind="path",
                    priority=64,
                    reversible=True,
                    source="builtin",
                    alias_category="PATH",
                )
            )

    # 7. OS 用户名路径段（优先级 62）
    if policy.mask_users:
        for pat in (_RE_UNIX_USER_PATH, _RE_WIN_USER_PATH):
            for m in pat.finditer(text):
                _check_deadline(deadline)
                spans.append(
                    Span(
                        start=m.start(2),
                        end=m.end(2),
                        kind="username",
                        priority=62,
                        reversible=True,
                        source="builtin",
                        alias_category="USER",
                    )
                )

    # 7b. SSH 公钥与指纹（优先级 85，保留算法前缀 ssh-ed25519 / SHA256: / MD5: 语义骨架）
    if policy.mask_ssh_identities:
        for m in _RE_SSH_PUBLIC_KEY.finditer(text):
            _check_deadline(deadline)
            spans.append(
                Span(
                    start=m.start("blob"),
                    end=m.end("blob"),
                    kind="ssh_public_key",
                    priority=85,
                    reversible=True,
                    source="builtin",
                    alias_category="SSH_PUBKEY",
                )
            )
        for m in _RE_SSH_FINGERPRINT.finditer(text):
            _check_deadline(deadline)
            spans.append(
                Span(
                    start=m.start("fp"),
                    end=m.end("fp"),
                    kind="ssh_fingerprint",
                    priority=85,
                    reversible=True,
                    source="builtin",
                    alias_category="SSH_FINGERPRINT",
                )
            )

    # 8. 内部域名与 HostName 完整主机名（优先级 60）
    if policy.mask_hosts:
        for m in _RE_INTERNAL_DOMAIN.finditer(text):
            _check_deadline(deadline)
            spans.append(
                Span(
                    start=m.start(),
                    end=m.end(),
                    kind="internal_host",
                    priority=60,
                    reversible=True,
                    source="builtin",
                    alias_category="HOST",
                )
            )
        for m in _RE_HOSTNAME_CONFIG.finditer(text):
            _check_deadline(deadline)
            host_val = m.group(1)
            if host_val.lower() in policy.public_doc_hosts or host_val.lower() == "localhost":
                continue
            spans.append(
                Span(
                    start=m.start(1),
                    end=m.end(1),
                    kind="host",
                    priority=60,
                    reversible=True,
                    source="builtin",
                    alias_category="HOST",
                )
            )

    # 9. IPv4-mapped IPv6（优先级 62）、IPv4 与 IPv6（优先级 60，保留 /CIDR、.port、%zone 骨架）
    if policy.mask_ips:
        for m in _RE_IPV4_MAPPED_IPV6.finditer(text):
            _check_deadline(deadline)
            ip_str = m.group(2)
            octets = _parse_ipv4_octets(ip_str)
            if octets is None:
                continue
            if _should_mask_ipv4(octets, policy) is None:
                continue
            spans.append(
                Span(
                    start=m.start(1),
                    end=m.end(1),
                    kind="ipv6",
                    priority=62,
                    reversible=True,
                    source="builtin",
                    alias_category="IPV6",
                    canonical_value=f"::ffff:{ip_str}",
                )
            )

        for m in _RE_IPV4_CIDR.finditer(text):
            _check_deadline(deadline)
            ip_str = m.group(1)
            prefix_ctx = text[max(0, m.start(1) - 2) : m.start(1)]
            if _RE_VERSION_PREFIX.search(prefix_ctx):
                continue
            octets = _parse_ipv4_octets(ip_str)
            if octets is None:
                continue
            cidr = m.group(2)
            if cidr is not None:
                try:
                    c_int = int(cidr)
                    if not (0 <= c_int <= 32):
                        continue
                except ValueError:
                    continue
            dot_port = m.group(3)
            if dot_port is not None:
                # Explicit version/chain labels are not tcpdump address.port.
                prefix = text[max(0, m.start(1) - 32) : m.start(1)]
                if re.search(r"(?i)\b(?:chain|version|ver|build)\s*[:=]\s*$", prefix):
                    continue
                try:
                    p_int = int(dot_port)
                    if not (1 <= p_int <= 65535):
                        continue
                except ValueError:
                    continue
            kind = _should_mask_ipv4(octets, policy)
            if kind is None:
                continue
            spans.append(
                Span(
                    start=m.start(1),
                    end=m.end(1),
                    kind=kind,
                    priority=60,
                    reversible=True,
                    source="builtin",
                    alias_category="IPV4",
                )
            )

        for m in _RE_IPV6.finditer(text):
            _check_deadline(deadline)
            raw_v6 = m.group(0)
            try:
                addr = ipaddress.IPv6Address(raw_v6)
            except ValueError:
                continue
            if not _should_mask_ipv6(addr, policy):
                continue
            spans.append(
                Span(
                    start=m.start(),
                    end=m.end(),
                    kind="ipv6",
                    priority=60,
                    reversible=True,
                    source="builtin",
                    alias_category="IPV6",
                    canonical_value=addr.compressed,
                )
            )

    # 10. MAC 地址（冒号/连字符归一化，严格放行 00:00:00:00:00:00、ff:ff:ff:ff:ff:ff、01:80:c2:*）
    if policy.mask_macs:
        for m in _RE_MAC_ADDRESS.finditer(text):
            _check_deadline(deadline)
            canon_mac, mac_class = classify_mac_address(m.group(0))
            if mac_class in ("unspecified", "broadcast", "ieee_link_local_multicast"):
                continue
            spans.append(
                Span(
                    start=m.start(),
                    end=m.end(),
                    kind="mac",
                    priority=60,
                    reversible=True,
                    source="builtin",
                    alias_category="MAC",
                    canonical_value=canon_mac,
                )
            )

    return spans


def _collect_project_and_custom_spans(
    text: str,
    policy: RedactionPolicySnapshot,
    deadline: float | None,
) -> list[Span]:
    """收集 PROJECT（优先级 40）与 L4 自定义关键词/受限正则（优先级 20）。"""
    spans: list[Span] = []

    # 1. 自动 Project 标题组（优先级 40，高于普通 TERM，低于路径/复合结构/L1）
    if policy.mask_project_titles and policy.project_titles:
        titles = sorted(
            {t.strip() for t in policy.project_titles if t and is_safe_free_text_project_title(t)},
            key=len,
            reverse=True,
        )
        for title in titles:
            _check_deadline(deadline)
            escaped = re.escape(title)
            # ASCII 词边界保护：防止把 app 变成 application 的子串
            prefix = r"(?<![A-Za-z0-9_])" if title[0].isascii() and title[0].isalnum() else ""
            suffix = r"(?![A-Za-z0-9_])" if title[-1].isascii() and title[-1].isalnum() else ""
            pat = re.compile(f"{prefix}{escaped}{suffix}")
            for m in pat.finditer(text):
                spans.append(
                    Span(
                        start=m.start(),
                        end=m.end(),
                        kind="project",
                        priority=40,
                        reversible=True,
                        source="project",
                        alias_category="PROJECT",
                    )
                )

    # 2. L4 自定义字面量关键词（优先级 25，最长优先）
    if policy.mask_custom_terms and policy.custom_terms:
        enabled_terms = sorted(
            (r for r in policy.custom_terms if r.enabled and r.term),
            key=lambda r: len(r.term),
            reverse=True,
        )
        fqdn_spans: list[tuple[int, int]] = []
        if policy.expand_custom_fqdn and policy.mask_hosts and policy.profile == "strict":
            for fm in _RE_FQDN_TOKEN.finditer(text):
                _check_deadline(deadline)
                if fm.group(1).lower() not in policy.public_doc_hosts:
                    fqdn_spans.append((fm.start(1), fm.end(1)))
        fqdn_starts = [start for start, _ in fqdn_spans]
        expanded_spans: set[tuple[int, int]] = set()
        for rule in enabled_terms:
            _check_deadline(deadline)
            flags = 0 if rule.case_sensitive else re.IGNORECASE
            escaped = re.escape(rule.term)
            if rule.word_boundary:
                pat = re.compile(rf"(?<!\w){escaped}(?!\w)", flags)
            else:
                pat = re.compile(escaped, flags)
            for m in pat.finditer(text):
                _check_deadline(deadline)
                idx = bisect_right(fqdn_starts, m.start()) - 1
                expanded_fqdn = idx >= 0 and m.end() <= fqdn_spans[idx][1]
                if expanded_fqdn:
                    fs, fe = fqdn_spans[idx]
                    if (fs, fe) not in expanded_spans:
                        expanded_spans.add((fs, fe))
                        spans.append(
                            Span(
                                start=fs,
                                end=fe,
                                kind="host",
                                priority=60,
                                reversible=True,
                                source="builtin",
                                alias_category="HOST",
                            )
                        )
                if not expanded_fqdn:
                    spans.append(
                        Span(
                            start=m.start(),
                            end=m.end(),
                            kind="custom_keyword",
                            priority=25,
                            reversible=True,
                            source="custom",
                            alias_category="CUSTOM_TERM",
                        )
                    )

    # 3. L4 受限遗留正则（优先级 20，默认不可逆）
    if policy.mask_custom_terms and policy.custom_regexes:
        for rule in policy.custom_regexes:
            _check_deadline(deadline)
            for m in rule.pattern.finditer(text):
                if m.end() > m.start():
                    spans.append(
                        Span(
                            start=m.start(),
                            end=m.end(),
                            kind=rule.kind or "custom_regex",
                            priority=20,
                            reversible=rule.reversible,
                            source="custom",
                            alias_category="CUSTOM_TERM" if rule.reversible else "",
                            replacement=None if rule.reversible else "<REDACTED:custom>",
                        )
                    )

    return spans


# ---------- 确定性区间仲裁（设计 0047 §5.2 #6） ----------


def _arbitrate_spans(candidates: Sequence[Span], deadline: float | None = None) -> list[Span]:
    """确定性区间仲裁：

    1. 优先级高、长度长、起点靠前的优先；
    2. 若 L1 不可逆区间与任意候选交叉，合并为不可逆 union（确保零明文碎片泄露）；
    3. 若高优先级区间完全包含低优先级区间（如 WS 包含 PROJECT/USER），高优先级胜出；
    4. 若两个区间发生非包含的交叉重叠，保守合并为不可逆 ``<REDACTED:overlap>``。
    """
    if not candidates:
        return []

    if len(candidates) > 8192:
        raise RedactionError("Span candidate limit exceeded", code="PRIVACY_LIMIT")
    ordered = sorted(
        candidates,
        key=lambda s: (-s.priority, -(s.end - s.start), s.start, s.kind),
    )
    accepted: list[Span] = []

    for index, cand in enumerate(ordered):
        if index % 128 == 0:
            _check_deadline(deadline)
        overlapping_indices = [
            idx
            for idx, existing in enumerate(accepted)
            if not (cand.end <= existing.start or cand.start >= existing.end)
        ]
        if not overlapping_indices:
            accepted.append(cand)
            continue

        # 检查是否被某个已接受的高优先级区间完全包含
        if len(overlapping_indices) == 1:
            ex = accepted[overlapping_indices[0]]
            if ex.start <= cand.start and cand.end <= ex.end:
                # 仅当新候选是 L1 而旧区间可恢复时，提升为 L1 不可逆（理论上 L1 已先排序）
                if not cand.reversible and ex.reversible:
                    accepted[overlapping_indices[0]] = Span(
                        start=ex.start,
                        end=ex.end,
                        kind="secret",
                        priority=100,
                        reversible=False,
                        source="builtin",
                        replacement="<REDACTED:secret>",
                    )
                continue

        # 发生部分交叉或跨多个已接受区间：合并为保守不可逆 union，杜绝残片泄露
        merged_start = min(cand.start, *(accepted[i].start for i in overlapping_indices))
        merged_end = max(cand.end, *(accepted[i].end for i in overlapping_indices))
        has_l1 = (not cand.reversible and cand.priority >= 100) or any(
            not accepted[i].reversible and accepted[i].priority >= 100 for i in overlapping_indices
        )
        merged = Span(
            start=merged_start,
            end=merged_end,
            kind="secret" if has_l1 else "overlap",
            priority=(
                100
                if has_l1
                else max(cand.priority, *(accepted[i].priority for i in overlapping_indices))
            ),
            reversible=False,
            source="builtin",
            replacement="<REDACTED:secret>" if has_l1 else "<REDACTED:overlap>",
        )
        # 移除被合并的旧区间并插入 union
        for idx in reversed(overlapping_indices):
            accepted.pop(idx)
        accepted.append(merged)

    accepted.sort(key=lambda s: s.start)
    return accepted


# ---------- 主入口 ----------


def redact(
    text: str,
    *,
    policy_snapshot: RedactionPolicySnapshot,
    scope: RedactionScope,
    structured_field_kind: str | None = None,
) -> RedactionResult:
    """对输入文本执行单趟结构化脱敏（设计 0047 §5）。

    - ``structured_field_kind="PROJECT"`` 时，整个非空文本作为结构化项目标题处理，
      使用易读标签 ``Project_abcdefghijkl``（除非含 L1 凭据，L1 一律优先不可逆）。
    """
    if not text:
        return RedactionResult(text="", segments=(), counts={}, status="ok")
    if policy_snapshot.profile == "none":
        seg = SafeSegment(
            kind="literal",
            text=text,
            orig_start=0,
            orig_end=len(text),
            red_start=0,
            red_end=len(text),
        )
        return RedactionResult(text=text, segments=(seg,), counts={}, status="ok")

    raw_bytes = len(text.encode("utf-8"))
    if raw_bytes > policy_snapshot.max_text_bytes:
        raise RedactionError(
            "Input text exceeds maximum redaction byte limit", code="PRIVACY_LIMIT"
        )

    deadline = (
        time.monotonic() + (policy_snapshot.max_scan_ms / 1000.0)
        if policy_snapshot.max_scan_ms > 0
        else None
    )

    # 结构化 PROJECT 标题字段特例（§4 & §4.2）
    if structured_field_kind == "PROJECT" and policy_snapshot.mask_project_titles:
        l1 = _collect_l1_spans(text, deadline, policy_snapshot.secret_values)
        if l1:
            # 标题内含凭据：整体 L1 不可逆，不复原
            repl = "<REDACTED:secret>"
            seg = SafeSegment(
                kind="irreversible",
                text=repl,
                category="secret",
                source="explicit-field",
                orig_start=0,
                orig_end=len(text),
                red_start=0,
                red_end=len(repl),
            )
            return RedactionResult(text=repl, segments=(seg,), counts={"secret": 1}, status="ok")
        alias = scope.alias_for("PROJECT", text, free_text=False, reversible=True)
        seg = SafeSegment(
            kind="alias",
            text=alias,
            category="project",
            source="explicit-field",
            orig_start=0,
            orig_end=len(text),
            red_start=0,
            red_end=len(alias),
        )
        return RedactionResult(
            text=alias,
            segments=(seg,),
            counts={"project": 1},
            status="ok",
            issued_aliases=frozenset({alias}),
        )

    candidates: list[Span] = []
    # L1 凭据与显式标签 PII：standard 与 strict 均开启
    candidates.extend(_collect_l1_spans(text, deadline, policy_snapshot.secret_values))
    candidates.extend(_collect_labeled_pii_spans(text, policy_snapshot, deadline))

    if policy_snapshot.profile == "strict":
        candidates.extend(_collect_url_spans(text, policy_snapshot, deadline))
        candidates.extend(_collect_composite_and_infra_spans(text, policy_snapshot, deadline))
        candidates.extend(_collect_project_and_custom_spans(text, policy_snapshot, deadline))
    else:
        # standard：L1 凭据（含 URL 凭据/查询参数）+ 标签 PII + L4 自定义词/正则 + Project
        url_secret_only_policy = RedactionPolicySnapshot(
            profile="standard",
            mask_secrets=True,
            mask_urls=False,
            public_doc_hosts=policy_snapshot.public_doc_hosts,
        )
        candidates.extend(_collect_url_spans(text, url_secret_only_policy, deadline))
        candidates.extend(_collect_project_and_custom_spans(text, policy_snapshot, deadline))

    final_spans = _arbitrate_spans(candidates, deadline)
    if not final_spans:
        seg = SafeSegment(
            kind="literal",
            text=text,
            orig_start=0,
            orig_end=len(text),
            red_start=0,
            red_end=len(text),
        )
        return RedactionResult(text=text, segments=(seg,), counts={}, status="ok")

    out_parts: list[str] = []
    segments: list[SafeSegment] = []
    counts: dict[str, int] = {}
    issued: set[str] = set()
    cursor = 0
    red_cursor = 0

    for sp in final_spans:
        if sp.start > cursor:
            lit = text[cursor : sp.start]
            out_parts.append(lit)
            segments.append(
                SafeSegment(
                    kind="literal",
                    text=lit,
                    orig_start=cursor,
                    orig_end=sp.start,
                    red_start=red_cursor,
                    red_end=red_cursor + len(lit),
                )
            )
            red_cursor += len(lit)

        raw_val = text[sp.start : sp.end]
        if sp.reversible and sp.alias_category:
            repl = scope.alias_for(
                sp.alias_category,
                raw_val,
                canonical_value=sp.canonical_value,
                free_text=True,
                reversible=True,
            )
            seg_kind: Literal["alias", "irreversible"] = "alias"
            issued.add(repl)
        else:
            repl = sp.replacement or f"<REDACTED:{sp.kind}>"
            seg_kind = "irreversible"

        out_parts.append(repl)
        segments.append(
            SafeSegment(
                kind=seg_kind,
                text=repl,
                category=sp.kind,
                source=sp.source,
                orig_start=sp.start,
                orig_end=sp.end,
                red_start=red_cursor,
                red_end=red_cursor + len(repl),
            )
        )
        red_cursor += len(repl)
        counts[sp.kind] = counts.get(sp.kind, 0) + 1
        cursor = sp.end

    if cursor < len(text):
        tail = text[cursor:]
        out_parts.append(tail)
        segments.append(
            SafeSegment(
                kind="literal",
                text=tail,
                orig_start=cursor,
                orig_end=len(text),
                red_start=red_cursor,
                red_end=red_cursor + len(tail),
            )
        )

    return RedactionResult(
        text="".join(out_parts),
        segments=tuple(segments),
        counts=counts,
        status="ok",
        issued_aliases=frozenset(issued),
    )


def resolve_exact(
    alias: str,
    *,
    scope: RedactionScope,
    issued_aliases: AbstractSet[str] | None = None,
    allowed_kinds: AbstractSet[str] | None = None,
) -> str | None:
    """精确还原别名（包装 ``RedactionScope.resolve_exact``）。"""
    return scope.resolve_exact(
        alias,
        issued_aliases=issued_aliases,
        allowed_kinds=allowed_kinds,
    )


def collect_project_titles(
    workspaces: Iterable[Mapping[str, Any] | str],
) -> tuple[str, ...]:
    """从工作区路径或 ``known-workspaces`` 记录集合提取去重后的 Project 标题列表。"""
    seen: set[str] = set()
    titles: list[str] = []
    for item in workspaces:
        if isinstance(item, str):
            title = project_title_from_workspace(item)
        elif isinstance(item, Mapping):
            title = project_title_from_workspace(
                item.get("place") or item.get("workspace") or item.get("root"),
                remote=item.get("remote"),
                explicit_title=item.get("title") or item.get("explicit_title"),
            )
        else:
            continue
        if title and title not in seen:
            seen.add(title)
            titles.append(title)
    return tuple(titles)
