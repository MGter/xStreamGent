"""L0 统一隐私别名类型注册表与完整前缀解析器（0047-RC v2.2 唯一真源）。

严禁 import L1+ 模块；供 redact_engine、privacy_proxy、agent/privacy_execution 共用。
"""

from __future__ import annotations

import re

# 60-bit Base32 短码（12 字符，[a-z2-7]）
ALIAS_CODE_LENGTH = 12
ALIAS_CODE_PATTERN = rf"[a-z2-7]{{{ALIAS_CODE_LENGTH}}}"

# LLM 友好型标准前缀（新签发）
CANONICAL_ALIAS_PREFIXES: tuple[str, ...] = (
    "WORKSPACE",
    "HOME",
    "PATH",
    "USER",
    "IPV4",
    "IPV6",
    "MAC",
    "HOST",
    "SSH_PUBKEY",
    "SSH_FINGERPRINT",
    "EMAIL",
    "URL",
    "CUSTOM_TERM",
)

# 旧版只读兼容前缀（识别但不放宽恢复授权）
LEGACY_ALIAS_PREFIXES: tuple[str, ...] = (
    "WS",
    "IP",
    "SSH",
    "KEY",
    "TERM",
)

# 全部允许识别的大写前缀（按长度降序排列以防前缀抢占）
ALL_UPPER_ALIAS_PREFIXES: tuple[str, ...] = tuple(
    sorted((*CANONICAL_ALIAS_PREFIXES, *LEGACY_ALIAS_PREFIXES), key=len, reverse=True)
)

ALL_ALIAS_KINDS: frozenset[str] = frozenset((*ALL_UPPER_ALIAS_PREFIXES, "PROJECT"))

# 工具执行层分类集合
ROOT_PATH_ALIAS_KINDS: frozenset[str] = frozenset({"WORKSPACE", "WS", "HOME", "PATH", "USER"})
PATH_ALIAS_KINDS: frozenset[str] = frozenset(
    {"WORKSPACE", "WS", "HOME", "PATH", "USER", "CUSTOM_TERM", "TERM"}
)
DATA_ALIAS_KINDS: frozenset[str] = frozenset(
    {
        "WORKSPACE",
        "WS",
        "HOME",
        "PATH",
        "USER",
        "HOST",
        "IPV4",
        "IPV6",
        "IP",
        "MAC",
        "EMAIL",
        "URL",
        "SSH",
        "SSH_PUBKEY",
        "SSH_FINGERPRINT",
        "KEY",
        "CUSTOM_TERM",
        "TERM",
        "PROJECT",
    }
)

_UPPER_ALT = "|".join(ALL_UPPER_ALIAS_PREFIXES)

# 完整锚定正则：匹配 {{TYPE_<12>}}、{{Project_<12>}} 或裸 Project_<12>
ALIAS_EXACT_RE = re.compile(
    rf"\{{\{{(?:(?:{_UPPER_ALT})_{ALIAS_CODE_PATTERN}|Project_{ALIAS_CODE_PATTERN})\}}\}}"
    rf"|(?<![\w{{])Project_{ALIAS_CODE_PATTERN}(?![\w}}])"
)

# 用于检测畸形/截断/未闭合占位符（执行层 fail-closed）
ALIAS_LIKE_RE = re.compile(
    rf"\{{{{1,2}}(?:{_UPPER_ALT}|Project)_|(?<!\w)(?:{_UPPER_ALT}|Project)_[a-z2-7]{{8,}}",
    re.I,
)

# 流式还原器缓冲窗口上限：最长合法 token（含 {{...}}）+ 安全余量
MAX_ALIAS_TOKEN_LEN = (
    max(len(p) for p in (*ALL_UPPER_ALIAS_PREFIXES, "Project")) + 1 + ALIAS_CODE_LENGTH + 4
)


def parse_alias_kind(token: str) -> str | None:
    """完整解析合法别名 token 的规范类别前缀，绝不对多段前缀（如 SSH_FINGERPRINT）截断。

    非法或未注册前缀返回 None。
    """
    if not token:
        return None
    if token.startswith("{{") and token.endswith("}}"):
        inner = token[2:-2]
    elif token.startswith("Project_"):
        inner = token
    else:
        return None
    suffix_len = ALIAS_CODE_LENGTH + 1  # "_" + 12 chars
    if len(inner) <= suffix_len or inner[-suffix_len] != "_":
        return None
    code = inner[-ALIAS_CODE_LENGTH:]
    if not all(("a" <= ch <= "z") or ("2" <= ch <= "7") for ch in code):
        return None
    prefix = inner[:-suffix_len]
    if prefix == "Project":
        return "PROJECT"
    if prefix in ALL_UPPER_ALIAS_PREFIXES:
        return prefix
    return None
