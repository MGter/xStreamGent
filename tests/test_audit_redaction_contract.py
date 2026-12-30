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
        assert "{{CUSTOM_TERM_" in out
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
    w1 = _re.search(r"\{\{WORKSPACE_[a-z2-7]{12}\}\}", s1)
    w2 = _re.search(r"\{\{WORKSPACE_[a-z2-7]{12}\}\}", s2)
    w3 = _re.search(r"\{\{WORKSPACE_[a-z2-7]{12}\}\}", s3)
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


# Native Linux/Windows CI already selects this contract suite.
def test_rc_b01_b02_local_user_key_atomic_permissions_corrupt_and_principal_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import concurrent.futures
    import os
    import stat

    from xsgent.privacy_identity import (
        LocalUserPrivacyIdentity,
        PrivacyIdentityError,
        derive_machine_alias_code,
        load_or_create_local_user_identity,
        resolve_os_principal,
        rotate_local_user_identity,
    )

    home = tmp_path / "xsg-home"
    home.mkdir(mode=0o700)

    # 并发首次初始化必须产出同一份密钥
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: load_or_create_local_user_identity(home), range(6)))
    keys = {r.key for r in results}
    assert len(keys) == 1
    assert all(r.key_generation == 1 for r in results)

    key_file = home / "privacy_master.key"
    assert key_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600

    # Principal 域隔离：root vs 普通用户即便同一密钥字节也产出完全不同短码
    id_root = LocalUserPrivacyIdentity(key=results[0].key, os_principal="posix-euid:0")
    id_user = LocalUserPrivacyIdentity(key=results[0].key, os_principal="posix-euid:1000")
    assert derive_machine_alias_code(id_root, "WORKSPACE", "/srv/app") != derive_machine_alias_code(
        id_user, "WORKSPACE", "/srv/app"
    )

    # 环境变量伪造不得影响 resolve_os_principal
    if os.name == "posix":
        monkeypatch.setenv("USER", "spoofed_root")
        monkeypatch.setenv("LOGNAME", "spoofed_root")
        assert resolve_os_principal() == f"posix-euid:{os.geteuid()}"

    # 权限过宽 fail-closed
    if os.name == "posix":
        key_file.chmod(0o644)
        with pytest.raises(PrivacyIdentityError) as exc_info:
            load_or_create_local_user_identity(home)
        assert exc_info.value.code == "PRIVACY_KEY_UNSAFE"
        key_file.chmod(0o600)

    if os.name == "nt":
        # Inherited ACL must not be accepted merely because file bytes are valid.
        unsafe = tmp_path / "unsafe"
        unsafe.mkdir()
        (unsafe / "privacy_master.key").write_bytes(key_file.read_bytes())
        with pytest.raises(PrivacyIdentityError) as exc_info:
            load_or_create_local_user_identity(unsafe)
        assert exc_info.value.code == "PRIVACY_KEY_UNSAFE"

    # 密钥文件损坏 fail-closed，绝不静默覆盖
    key_file.write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(PrivacyIdentityError) as exc_info:
        load_or_create_local_user_identity(home)
    assert exc_info.value.code == "PRIVACY_KEY_CORRUPT"
    assert key_file.read_text(encoding="utf-8") == "{corrupt-json"

    # 显式轮换恢复并递增 generation
    rotated = rotate_local_user_identity(home)
    assert rotated.key != results[0].key
    rotated2 = rotate_local_user_identity(home)
    assert rotated2.key_generation == rotated.key_generation + 1
    assert rotated2.key != rotated.key


def test_rc_identity_key_is_never_sent_and_missing_key_does_not_rotate(tmp_path: Path) -> None:
    import base64

    from xsgent.privacy_identity import PrivacyIdentityError, load_or_create_local_user_identity
    from xsgent.privacy_proxy import (
        PrivacyPolicySnapshot,
        PrivacyProxyError,
        PrivacyScope,
        guard_protocol_body,
        transform_outbound_request,
    )

    identity = load_or_create_local_user_identity(tmp_path)
    secret = base64.b64encode(identity.key).decode("ascii")
    assert secret not in repr(identity)
    scope = PrivacyScope(identity=identity)
    policy = PrivacyPolicySnapshot(enabled=True)
    key_file = tmp_path / "privacy_master.key"
    messages = [
        {"role": "user", "content": f"raw fixture {secret} and hex {identity.key.hex()}"},
        {"role": "tool", "tool_call_id": "c1", "content": key_file.read_text(encoding="utf-8")},
    ]
    for _ in range(2):
        view = transform_outbound_request(messages, None, policy=policy, scope=scope)
        serialized = json.dumps(view.redacted_messages)
        assert secret not in serialized and identity.key.hex() not in serialized
        assert not view.issued_aliases
    with pytest.raises(PrivacyProxyError, match="identity material"):
        guard_protocol_body({"provider_extension": secret}, policy, scope)
    key_file.unlink()
    with pytest.raises(PrivacyIdentityError) as exc:
        load_or_create_local_user_identity(tmp_path)
    assert exc.value.code == "PRIVACY_KEY_MISSING"
    assert not key_file.exists()
