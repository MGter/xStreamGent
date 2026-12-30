"""44-A 脱敏契约与 Fail-closed 回归测试（设计 0044 §44-A）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from xsgent.app.audit.redact import (
    KeywordRule,
    RedactConfigError,
    RedactionSession,
    RedactReport,
    RedactRulesConfig,
    dry_run_scan,
    load_custom_redact_patterns,
    load_redact_rules_config,
    project_session_stats_only,
    redact_obj,
    redact_text,
    validate_safe_regex,
)


def test_dynamic_dict_keys_and_locations_never_leak_secrets() -> None:
    secret_key = "/Users/alice/secret_project/sk-SUPERSECRETKEY1234567890"
    raw = {
        "by_cwd": {
            secret_key: {
                "note": "Contact alice@corp.example.com on 10.20.30.40",
                "token": "ghp_1234567890abcdefghij1234567890",
            }
        }
    }
    session = RedactionSession(
        profile="strict",
        config=RedactRulesConfig(),
        workspaces=["/Users/alice/secret_project"],
    )
    report = RedactReport(profile="strict")
    cleaned = redact_obj(raw, profile="strict", report=report, session=session)

    dumped = json.dumps(cleaned, ensure_ascii=False)
    rep_dumped = json.dumps(report.to_dict(), ensure_ascii=False)
    for sensitive in (
        "secret_project",
        "sk-SUPERSECRETKEY1234567890",
        "alice@corp.example.com",
        "10.20.30.40",
        "ghp_1234567890abcdefghij1234567890",
    ):
        assert sensitive not in dumped
        assert sensitive not in rep_dumped
    assert report.hits >= 4


def test_custom_keywords_apply_in_both_standard_and_strict_longest_first(tmp_path: Path) -> None:
    cfg_path = tmp_path / "audit_redact.toml"
    cfg_path.write_text(
        """
schema_version = 2
default_profile = "strict"

[[keywords]]
id = "k1"
term = "Project Phoenix"

[[keywords]]
id = "k2"
term = "Project Phoenix Core"
""",
        encoding="utf-8",
    )
    cfg = load_redact_rules_config(cfg_path)
    text = "Deploying Project Phoenix Core alongside Project Phoenix."

    for prof in ("standard", "strict"):
        sess = RedactionSession(profile=prof, config=cfg)  # type: ignore[arg-type]
        out = redact_text(text, profile=prof, session=sess)  # type: ignore[arg-type]
        assert "Project Phoenix" not in out
        assert "{{TERM_" in out
        assert " Core" not in out


def test_fail_closed_on_invalid_toml_or_redos_regex(tmp_path: Path) -> None:
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text("terms = [unclosed\n", encoding="utf-8")
    with pytest.raises(RedactConfigError):
        load_redact_rules_config(bad_toml)

    bad_regex_toml = tmp_path / "redos.toml"
    bad_regex_toml.write_text('patterns = ["(a+)+$"]\n', encoding="utf-8")
    with pytest.raises(RedactConfigError):
        load_custom_redact_patterns(bad_regex_toml)

    with pytest.raises(RedactConfigError):
        validate_safe_regex(r"(foo|bar)\1")


def test_redaction_session_consistent_aliases_and_no_secret_equality_numbering() -> None:
    cfg = RedactRulesConfig(keywords=[KeywordRule(id="kw1", term="AcmeCorp")])
    sess = RedactionSession(
        profile="strict", config=cfg, workspaces=["/work/repo-a", "/work/repo-b"]
    )

    s1 = redact_text(
        "tui@prod-box:1234 /work/repo-a AcmeCorp sk-AAAABBBBCCCCDDDDEEEE",
        profile="strict",
        session=sess,
    )
    s2 = redact_text(
        "web@prod-box:5678 /work/repo-a AcmeCorp sk-AAAABBBBCCCCDDDDEEEE",
        profile="strict",
        session=sess,
    )
    s3 = redact_text(
        "cli@other-box:9999 /work/repo-b sk-ZZZZYYYYXXXXWWWWVVVV", profile="strict", session=sess
    )

    # Same host & workspace get identical per-bundle 12-char Base32 HMAC aliases
    import re as _re
    h1 = _re.search(r"\{\{HOST_[a-z2-7]{12}\}\}", s1)
    h2 = _re.search(r"\{\{HOST_[a-z2-7]{12}\}\}", s2)
    h3 = _re.search(r"\{\{HOST_[a-z2-7]{12}\}\}", s3)
    w1 = _re.search(r"\{\{WS_[a-z2-7]{12}\}\}", s1)
    w2 = _re.search(r"\{\{WS_[a-z2-7]{12}\}\}", s2)
    w3 = _re.search(r"\{\{WS_[a-z2-7]{12}\}\}", s3)
    assert h1 and h2 and h3 and h1.group(0) == h2.group(0) and h1.group(0) != h3.group(0)
    assert w1 and w2 and w3 and w1.group(0) == w2.group(0) and w1.group(0) != w3.group(0)
    # Secrets NEVER get sequential numbering
    assert "<REDACTED:api_key_sk>" in s1
    assert "<REDACTED:api_key_sk>" in s3
    assert "SECRET_001" not in s1


def test_stats_only_allowlist_projection_strips_messages_titles_and_raw_cwd() -> None:
    raw_audit = {
        "schema_version": "2.0",
        "data_completeness": "full",
        "session": {
            "id": "20261229-120000-abcdef",
            "title": "Top Secret Incident Title",
            "cwd": "/Users/alice/private-repo",
            "model": "gpt-test",
            "task_archetype": "qa_research",
        },
        "usage": {"llm_calls": 5, "total_tokens": 12345},
        "tools": {"total_calls": 3, "by_name": {"read_file": {"calls": 3, "errors": 0}}},
        "diagnostics": {
            "health_score": 88,
            "issues": [{"code": "R01", "severity": "info", "detail": "secret detail"}],
        },
        "messages": [{"message": {"role": "user", "content": "CONFIDENTIAL USER PROMPT"}}],
    }
    sess = RedactionSession(
        profile="strict", config=RedactRulesConfig(), workspaces=["/Users/alice/private-repo"]
    )
    projected = project_session_stats_only(raw_audit, session=sess, profile="strict")
    dumped = json.dumps(projected, ensure_ascii=False)

    assert "messages" not in projected
    assert "CONFIDENTIAL USER PROMPT" not in dumped
    assert "Top Secret Incident Title" not in dumped
    assert "/Users/alice/private-repo" not in dumped
    assert "secret detail" not in dumped
    assert projected["session"]["id"] == "SESSION_001"
    assert projected["session"]["workspace_alias"] == "WS_001"
    assert projected["usage"]["total_tokens"] == 12345


def test_dry_run_scan_never_mutates_input_or_leaks_plaintext() -> None:
    raw = {"secret": "sk-1234567890abcdef1234567890", "email": "dev@secret.org"}
    snap = dict(raw)
    rep = dry_run_scan(raw, profile="strict")
    assert raw == snap
    rep_str = json.dumps(rep.to_dict(), ensure_ascii=False)
    assert "sk-1234567890abcdef1234567890" not in rep_str
    assert "dev@secret.org" not in rep_str
    assert rep.hits >= 2


def test_redaction_rules_reject_ambiguous_regex_and_arbitrary_replacement(tmp_path: Path) -> None:
    for pattern in (r"(a|aa)+$", r"(?:aa?)+b", r"a*a*a*b", r"\w+\w+!"):
        with pytest.raises(RedactConfigError):
            validate_safe_regex(pattern)
    assert validate_safe_regex(r"legacy-[0-9]+").fullmatch("legacy-123")
    path = tmp_path / "rules.toml"
    path.write_text(
        'schema_version = 2\n[[keywords]]\nterm = "sensitive"\nreplacement = "INJECTED-CANARY"\n',
        encoding="utf-8",
    )
    with pytest.raises(RedactConfigError, match="替换"):
        load_redact_rules_config(path)


def test_rule_revision_not_plain_hash(tmp_path: Path) -> None:
    import hashlib

    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    text = 'terms = ["SYNTHETIC-TEST"]\n'
    a, b = first / "rules.toml", second / "rules.toml"
    a.write_text(text)
    b.write_text(text)
    rev = load_redact_rules_config(a).revision
    assert rev == load_redact_rules_config(a).revision
    assert rev != load_redact_rules_config(b).revision
    assert not hashlib.sha256(text.encode()).hexdigest().startswith(rev)


def test_l1_masks_unterminated_key_and_numeric_password() -> None:
    text = "password=87654321\n-----BEGIN PRIVATE KEY-----\nsecret-tail"
    result = redact_text(text)
    assert "87654321" not in result and "secret-tail" not in result
