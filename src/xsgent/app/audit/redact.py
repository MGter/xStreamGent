"""审计导出分级脱敏与干跑预审（设计 0010 §8.1）。

档位：
- ``standard``（默认）：复用 ``output_filter.redact`` + 私钥块 + JWT；
- ``strict``：叠加内网 IP、``writer_identity`` 主机名哈希、本机用户名与绝对路径泛化、
  以及 ``~/.xsgent/audit_redact.toml`` 中的自定义正则；
- ``none``：原样保留（仅显式 ``--unsafe-no-redact`` 使用，报告会打 ``UNREDACTED`` 标记）。

``dry_run_scan`` 仅返回规则类别、命中次数与路径位置，绝不回显明文敏感值。
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.output_filter import redact as base_redact
from xsgent.config import xsgent_home

RedactProfile = Literal["standard", "strict", "none"]

_RE_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.S,
)
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_RE_SK_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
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

# standard 档位单独统计命中的敏感模式（用于 dry-run，绝不回显原文）
_COUNT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", _RE_PRIVATE_KEY),
    ("jwt", _RE_JWT),
    ("api_key_sk", _RE_SK_KEY),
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


def custom_redact_config_path() -> Path:
    """用户自定义敏感词表路径：``~/.xsgent/audit_redact.toml``。"""
    return xsgent_home() / "audit_redact.toml"


def load_custom_redact_patterns(
    path: Path | None = None,
) -> list[tuple[str, re.Pattern[str]]]:
    """加载 ``audit_redact.toml`` 中的自定义敏感词/正则。

    支持格式：
    ```toml
    patterns = ["internal\\.example\\.com", "proj-secret-\\w+"]
    terms = ["客户A", "内部代号"]
    ```
    """
    target = path if path is not None else custom_redact_config_path()
    if not target.is_file():
        return []
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in data.get("patterns", ()) if isinstance(data.get("patterns"), list) else ():
        if isinstance(raw, str) and raw.strip():
            try:
                compiled.append(("custom_pattern", re.compile(raw)))
            except re.error:
                continue
    for term in data.get("terms", ()) if isinstance(data.get("terms"), list) else ():
        if isinstance(term, str) and term.strip():
            compiled.append(("custom_term", re.compile(re.escape(term))))
    return compiled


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
            "by_kind": dict(self.by_kind),
            "unredacted": self.unredacted,
            "sample_locations": list(self.locations[:20]),
        }


def _hash_host(host: str) -> str:
    return "host-" + hashlib.sha256(host.encode("utf-8")).hexdigest()[:6]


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


def redact_text(
    text: str,
    *,
    profile: RedactProfile = "standard",
    workspace: str | None = None,
    home: str | None = None,
    custom_patterns: list[tuple[str, re.Pattern[str]]] | None = None,
    report: RedactReport | None = None,
    location: str | None = None,
) -> str:
    """按档位脱敏一段文本；可选写入 ``report``。"""
    if not text:
        return text
    if profile == "none":
        if report is not None:
            report.unredacted = True
        return text

    out = text
    # 1. 私钥、JWT 与裸 sk- 密钥
    for kind, pattern in (
        ("private_key", _RE_PRIVATE_KEY),
        ("jwt", _RE_JWT),
        ("api_key_sk", _RE_SK_KEY),
    ):
        out, n = pattern.subn(f"<REDACTED:{kind}>", out)
        if report is not None and n:
            report.add(kind, n, location)

    # 2. 复用核心 output_filter.redact（先统计再替换，不回显值）
    before = out
    for kind, pattern in _COUNT_PATTERNS[3:]:
        matches = len(pattern.findall(before))
        if report is not None and matches:
            report.add(kind, matches, location)
    out = base_redact(out)

    # 3. strict 档位：路径、IP、主机名、自定义词表
    if profile == "strict":
        if workspace:
            ws = workspace.rstrip("/\\")
            if ws and ws in out:
                n = out.count(ws)
                out = out.replace(ws, "<WORKSPACE>")
                if report is not None:
                    report.add("workspace_path", n, location)
        home_dir = home if home is not None else str(Path.home())
        if home_dir:
            hm = home_dir.rstrip("/\\")
            if hm and hm in out:
                n = out.count(hm)
                out = out.replace(hm, "<HOME>")
                if report is not None:
                    report.add("home_path", n, location)

        def sub_host(m: re.Match[str]) -> str:
            return f"{m.group(1)}@{_hash_host(m.group(2))}:{m.group(3)}"

        out, n_host = _RE_WRITER_HOST.subn(sub_host, out)
        if report is not None and n_host:
            report.add("hostname", n_host, location)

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
            report.add("ssh_target", n_ssh, location)

        out, n_ip = _RE_PRIVATE_IP.subn("<INTERNAL_IP>", out)
        if report is not None and n_ip:
            report.add("internal_ip", n_ip, location)

        n_pub_ip = 0

        def sub_public_ip(m: re.Match[str]) -> str:
            nonlocal n_pub_ip
            octets = _parse_ipv4_octets(m.group(1))
            if octets is None or _is_preserved_ipv4(octets) or _is_private_ipv4(octets):
                return m.group(0)
            n_pub_ip += 1
            return "<PUBLIC_IP>"

        out = _RE_PUBLIC_IPV4.sub(sub_public_ip, out)
        if report is not None and n_pub_ip:
            report.add("public_ipv4", n_pub_ip, location)

        patterns = custom_patterns if custom_patterns is not None else load_custom_redact_patterns()
        for kind, pattern in patterns:
            out, n_custom = pattern.subn("<REDACTED:custom>", out)
            if report is not None and n_custom:
                report.add(kind, n_custom, location)

    return out


def redact_obj(
    value: Any,
    *,
    profile: RedactProfile = "standard",
    workspace: str | None = None,
    home: str | None = None,
    custom_patterns: list[tuple[str, re.Pattern[str]]] | None = None,
    report: RedactReport | None = None,
    path: str = "$",
) -> Any:
    """递归脱敏 JSON 兼容对象中的字符串。"""
    if profile == "none":
        if report is not None:
            report.unredacted = True
        return value
    patterns = (
        custom_patterns
        if custom_patterns is not None
        else (load_custom_redact_patterns() if profile == "strict" else [])
    )
    if isinstance(value, str):
        return redact_text(
            value,
            profile=profile,
            workspace=workspace,
            home=home,
            custom_patterns=patterns,
            report=report,
            location=path,
        )
    if isinstance(value, list):
        return [
            redact_obj(
                item,
                profile=profile,
                workspace=workspace,
                home=home,
                custom_patterns=patterns,
                report=report,
                path=f"{path}[{idx}]",
            )
            for idx, item in enumerate(value)
        ]
    if isinstance(value, dict):
        return {
            key: redact_obj(
                item,
                profile=profile,
                workspace=workspace,
                home=home,
                custom_patterns=patterns,
                report=report,
                path=f"{path}.{key}",
            )
            for key, item in value.items()
        }
    return value


def dry_run_scan(
    value: Any,
    *,
    profile: RedactProfile = "standard",
    workspace: str | None = None,
    home: str | None = None,
    custom_patterns: list[tuple[str, re.Pattern[str]]] | None = None,
) -> RedactReport:
    """干跑预审：统计待导出对象会命中的脱敏规则与位置，绝不修改原对象也不输出明文。"""
    report = RedactReport(profile=profile)
    redact_obj(
        value,
        profile=profile,
        workspace=workspace,
        home=home,
        custom_patterns=custom_patterns,
        report=report,
    )
    # 合并 by_kind 顺序稳定
    report.by_kind = dict(Counter(report.by_kind).most_common())
    return report
