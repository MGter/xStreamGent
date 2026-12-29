"""44-C 脱敏规则 CAS API 与 Web 路由测试（设计 0044 §44-C）。"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from pydantic import SecretStr
from starlette.testclient import TestClient

from xsgent.agent.session import SessionStore
from xsgent.app.audit.redact import (
    KeywordRule,
    RedactRevisionConflictError,
    RedactRulesConfig,
    load_redact_rules_config,
    save_redact_rules_config,
)
from xsgent.config import Settings
from xsgent.web.hub import Hub
from xsgent.web.server import create_app, create_pairing_ticket


def test_save_redact_rules_cas_conflict_and_permissions(tmp_path: Path) -> None:
    cfg_path = tmp_path / "audit_redact.toml"
    cfg_path.write_text('patterns = ["legacy-[0-9]+"]\nterms = ["OldTerm"]\n', encoding="utf-8")

    loaded = load_redact_rules_config(cfg_path)
    assert loaded.legacy_regex_patterns == ["legacy-[0-9]+"]
    rev1 = loaded.revision

    # Save with matching expected_revision succeeds and preserves legacy regex
    updated = save_redact_rules_config(
        RedactRulesConfig(
            default_profile="strict",
            keywords=[KeywordRule(id="kw_1", term="NewClient")],
        ),
        cfg_path,
        expected_revision=rev1,
        preserve_legacy_regex=True,
    )
    assert updated.revision != rev1
    assert updated.legacy_regex_patterns == ["legacy-[0-9]+"]
    assert load_redact_rules_config(cfg_path).legacy_regex_patterns == ["legacy-[0-9]+"]
    if os.name == "posix":
        mode = stat.S_IMODE(cfg_path.stat().st_mode)
        assert mode == 0o600

    # Stale expected_revision triggers CAS conflict
    with pytest.raises(RedactRevisionConflictError) as exc_info:
        save_redact_rules_config(
            RedactRulesConfig(keywords=[KeywordRule(id="kw_2", term="Other")]),
            cfg_path,
            expected_revision=rev1,
        )
    assert exc_info.value.current_revision == updated.revision


def test_web_redact_rules_cas_idempotency_and_test_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / ".xsgent"))
    ws = tmp_path / "workspace"
    ws.mkdir()

    hub = Hub(
        settings=Settings(api_key=SecretStr("fake-test-key"), model="fake-model"),
        root=ws,
        store=SessionStore(tmp_path / "sessions"),
    )
    token = "test-audit-token-123"
    app = create_app(hub, token)
    client = TestClient(app, headers={"Origin": "http://testserver"})
    login = client.get(f"/?ticket={create_pairing_ticket(token)}", follow_redirects=False)
    assert login.status_code in (200, 302, 303)

    # 1. GET initial rules
    r_get = client.get("/api/audit/redact-rules")
    assert r_get.status_code == 200
    assert r_get.headers.get("cache-control") == "no-store"
    body1 = r_get.json()
    rev1 = body1["revision"]

    # 2. Reject regex submission from Web
    r_bad = client.put(
        "/api/audit/redact-rules",
        json={"expectedRevision": rev1, "patterns": ["foo.*"]},
    )
    assert r_bad.status_code == 400

    # 3. PUT with CAS + operationId succeeds
    payload = {
        "expectedRevision": rev1,
        "operationId": "op-save-1",
        "default_profile": "strict",
        "builtins": {"secrets": False, "ips": True},
        "keywords": [{"id": "kw_1", "term": "SecretProjectX"}],
    }
    r_put = client.put("/api/audit/redact-rules", json=payload)
    assert r_put.status_code == 200
    assert r_put.headers.get("cache-control") == "no-store"
    saved = r_put.json()
    assert saved["builtins"]["secrets"] is True  # L1 cannot be disabled
    rev2 = saved["revision"]
    assert rev2 != rev1

    # 4. Idempotent retry with same operationId returns 200 with same revision
    r_retry = client.put("/api/audit/redact-rules", json=payload)
    assert r_retry.status_code == 200
    assert r_retry.json()["revision"] == rev2

    # 5. Stale expectedRevision with new operationId returns 409 conflict
    r_conflict = client.put(
        "/api/audit/redact-rules",
        json={
            "expectedRevision": rev1,
            "operationId": "op-save-2",
            "keywords": [{"id": "kw_2", "term": "Stale"}],
        },
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == "REDACT_RULES_CONFLICT"
    assert r_conflict.json()["currentRevision"] == rev2

    # 6. POST /api/audit/redact-rules/test works in-memory without mutating disk
    r_test = client.post(
        "/api/audit/redact-rules/test",
        json={
            "sample": "SecretProjectX and AdhocTerm with sk-AAAABBBBCCCCDDDDEEEE",
            "profile": "strict",
            "adhoc_keywords": ["AdhocTerm"],
        },
    )
    assert r_test.status_code == 200
    t_body = r_test.json()
    assert "SecretProjectX" not in t_body["redacted_text"]
    assert "AdhocTerm" not in t_body["redacted_text"]
    assert "sk-AAAABBBBCCCCDDDDEEEE" not in t_body["redacted_text"]
    assert t_body["redaction"]["hits"] >= 3

    # 7. Web export preview rejects redact_profile='none'
    r_none = client.post(
        "/api/audit/export/preview",
        json={"redact_profile": "none"},
    )
    assert r_none.status_code == 400


def test_rules_revision_is_for_exact_persisted_bytes_across_newline_styles(tmp_path: Path) -> None:
    cfg_path = tmp_path / "audit_redact.toml"
    saved = save_redact_rules_config(
        RedactRulesConfig(keywords=[KeywordRule(id="kw", term="synthetic-example")]),
        cfg_path,
    )
    assert b"\r\n" not in cfg_path.read_bytes()
    assert load_redact_rules_config(cfg_path).revision == saved.revision
    # An editor changing the physical line endings is an actual file revision.
    cfg_path.write_bytes(cfg_path.read_bytes().replace(b"\n", b"\r\n"))
    changed = load_redact_rules_config(cfg_path)
    assert changed.revision != saved.revision
    with pytest.raises(RedactRevisionConflictError):
        save_redact_rules_config(changed, cfg_path, expected_revision=saved.revision)
