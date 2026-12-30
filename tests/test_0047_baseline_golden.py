"""47-0 基线黄金样本与无明文回归守卫（设计 0047 §11 47-0）。

本测试仅使用完全虚构的合成样本，锁定 47-A 引擎迁移前的 0044 脱敏行为、
`output_filter.redact` 凭据覆盖范围、以及 L0/L1/L3 既定契约，不新增任何运行功能。
"""

from __future__ import annotations

import json
from typing import Any

from xsgent.agent.output_filter import redact as base_output_redact
from xsgent.app.audit.redact import (
    KeywordRule,
    RedactionSession,
    RedactReport,
    RedactRulesConfig,
    project_session_stats_only,
    redact_obj,
    redact_text,
)

# 完全虚构的合成敏感样本（不含任何真实审计数据、密钥或个人身份）
_SYNTHETIC_PEM = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "SYNTHETICKEYMATERIAL0000000000000000000000000000000000\n"
    "-----END OPENSSH PRIVATE KEY-----"
)
_SYNTHETIC_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiJzeW50aGV0aWMtdXNlciJ9."
    "syntheticSignaturePart1234567890"
)
_SYNTHETIC_SK = "sk-SYNTHETICTESTKEY1234567890abcdef"
_SYNTHETIC_GHP = "ghp_syntheticTokenValue1234567890abcdef"
_SYNTHETIC_BEARER = "Authorization: Bearer synthetic_bearer_secret_987654"
_SYNTHETIC_URL_CRED = "https://demo_user:demo_pass_secret@git.corp-demo.internal/repo.git"
_SYNTHETIC_EMAIL = "demo.engineer@example-mail.test"
_SYNTHETIC_IP = "10.88.77.66"
_SYNTHETIC_WORKSPACE = "/home/demo/OrchidDemo"
_SYNTHETIC_WIN_PATH = r"C:\Users\demo_win\WorkRepo\config.toml"


def test_47_0_golden_l1_secrets_never_leak_in_audit_or_output_filter() -> None:
    """锁定 0044 审计脱敏与 output_filter 对 L1 凭据的零明文基线。"""
    payload = "\n".join(
        [
            _SYNTHETIC_PEM,
            f"jwt={_SYNTHETIC_JWT}",
            f"openai={_SYNTHETIC_SK}",
            f"github={_SYNTHETIC_GHP}",
            _SYNTHETIC_BEARER,
            f"clone={_SYNTHETIC_URL_CRED}",
            "password=synthetic_db_password_42",
        ]
    )

    for profile in ("standard", "strict"):
        report = RedactReport(profile=profile)  # type: ignore[arg-type]
        session = RedactionSession(profile=profile, config=RedactRulesConfig())  # type: ignore[arg-type]
        out = redact_text(payload, profile=profile, report=report, session=session)  # type: ignore[arg-type]
        rep_json = json.dumps(report.to_dict(), ensure_ascii=False)
        for secret in (
            "SYNTHETICKEYMATERIAL",
            "syntheticSignaturePart1234567890",
            _SYNTHETIC_SK,
            _SYNTHETIC_GHP,
            "synthetic_bearer_secret_987654",
            "demo_pass_secret",
            "synthetic_db_password_42",
        ):
            assert secret not in out, f"profile={profile} leaked {secret}"
            assert secret not in rep_json, f"profile={profile} report leaked {secret}"
        assert report.hits >= 6

    filtered = base_output_redact(
        f"{_SYNTHETIC_BEARER}\n{_SYNTHETIC_URL_CRED}\npassword=synthetic_db_password_42"
    )
    assert "synthetic_bearer_secret_987654" not in filtered
    assert "demo_pass_secret" not in filtered
    assert "synthetic_db_password_42" not in filtered


def test_47_0_golden_strict_l2_l3_l4_and_safe_exceptions() -> None:
    """锁定 strict 下 L2/L3/L4 脱敏与安全例外（loopback / RFC 5737）基线。"""
    cfg = RedactRulesConfig(
        keywords=[
            KeywordRule(id="kw_long", term="NovaProject Platform"),
            KeywordRule(id="kw_short", term="NovaProject"),
        ]
    )
    session = RedactionSession(
        profile="strict",
        config=cfg,
        workspaces=[_SYNTHETIC_WORKSPACE],
    )
    sample = (
        f"ws={_SYNTHETIC_WORKSPACE}/src/app.py "
        f"win={_SYNTHETIC_WIN_PATH} "
        f"host=devbox.internal ip={_SYNTHETIC_IP} "
        f"loopback=127.0.0.1 doc=192.0.2.10 "
        f"mail={_SYNTHETIC_EMAIL} "
        "proj=NovaProject Platform"
    )
    report = RedactReport(profile="strict")
    out = redact_text(sample, profile="strict", report=report, session=session)

    for forbidden in (
        _SYNTHETIC_WORKSPACE,
        "demo_win",
        "devbox.internal",
        _SYNTHETIC_IP,
        _SYNTHETIC_EMAIL,
        "NovaProject",
    ):
        assert forbidden not in out, f"strict leaked {forbidden}: {out}"

    # 既有安全例外：loopback 与 RFC 5737 文档 IP 不应被误杀
    assert "127.0.0.1" in out
    assert "192.0.2.10" in out


def test_47_0_golden_stats_only_whitelist_blocks_raw_workspace_and_messages() -> None:
    """锁定 stats_only 白名单投影，确保不泄露原始工作区名或对话正文。"""
    raw_session: dict[str, Any] = {
        "session_id": "20261229-000000-synthetic",
        "title": "OrchidDemo secret debugging",
        "workspace": _SYNTHETIC_WORKSPACE,
        "model": "gpt-test",
        "provider": "openai",
        "turns": 3,
        "messages": [
            {"role": "user", "content": f"Check {_SYNTHETIC_WORKSPACE} token={_SYNTHETIC_SK}"}
        ],
        "unknown_extra_field": "MUST_NOT_PASS_THROUGH",
    }
    projected = project_session_stats_only(raw_session)
    dumped = json.dumps(projected, ensure_ascii=False)
    for forbidden in (
        "OrchidDemo",
        _SYNTHETIC_WORKSPACE,
        _SYNTHETIC_SK,
        "MUST_NOT_PASS_THROUGH",
    ):
        assert forbidden not in dumped


def test_47_0_golden_nested_object_redaction_preserves_structure() -> None:
    """锁定嵌套对象（含动态 dict key）脱敏后的结构完整性与零原值泄漏。"""
    session = RedactionSession(
        profile="strict",
        config=RedactRulesConfig(keywords=[KeywordRule(id="kw1", term="NovaProject")]),
        workspaces=[_SYNTHETIC_WORKSPACE],
    )
    raw = {
        "by_workspace": {
            _SYNTHETIC_WORKSPACE: {
                "owner": _SYNTHETIC_EMAIL,
                "host_ip": _SYNTHETIC_IP,
                "project": "NovaProject",
                "count": 7,
                "ok": True,
            }
        }
    }
    cleaned = redact_obj(raw, profile="strict", session=session)
    assert isinstance(cleaned, dict)
    assert isinstance(cleaned["by_workspace"], dict)
    dumped = json.dumps(cleaned, ensure_ascii=False)
    for forbidden in (_SYNTHETIC_WORKSPACE, _SYNTHETIC_EMAIL, _SYNTHETIC_IP, "NovaProject"):
        assert forbidden not in dumped
    inner = next(iter(cleaned["by_workspace"].values()))
    assert inner["count"] == 7
    assert inner["ok"] is True
