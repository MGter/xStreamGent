"""47-B 审计脱敏预览接口（R16, R20）与 L1 零泄露契约测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr
from starlette.testclient import TestClient

from xsgent.agent.session import SessionStore
from xsgent.config import Settings
from xsgent.web.hub import Hub
from xsgent.web.server import create_app, create_pairing_ticket


def _make_authed_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / ".xsgent"))
    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    settings = Settings(
        api_key=SecretStr("sk-synthetic-test-0000"),
        base_url="http://127.0.0.1:9/v1",
        model="synthetic-test",
    )
    hub = Hub(settings=settings, root=ws, store=SessionStore(tmp_path / "sessions"))
    token = "test-0047-preview-token"
    app = create_app(hub, token)
    client = TestClient(app)
    login = client.get(f"/?ticket={create_pairing_ticket(token)}", follow_redirects=False)
    assert login.status_code in (200, 302, 303)
    return client


def test_r16_r20_audit_redact_test_returns_structured_preview_and_no_l1_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R16 & R20: 返回结构化 segments/cards/counts/revision 等字段，且 L1 绝无泄露。"""
    client = _make_authed_client(tmp_path, monkeypatch)
    secret_a = "sk-SYNTHETICTESTKEY1111111111111111"
    secret_b = "sk-SYNTHETICTESTKEY2222222222222222"
    sample = (
        f"title=OrchidDemo ws=/home/demo/OrchidDemo/src "
        f"k1={secret_a} k2={secret_b} xss=<script>alert(1)</script>"
    )
    resp = client.post(
        "/api/audit/redact-rules/test",
        json={
            "sample": sample,
            "profile": "strict",
            "workspaces": ["/home/demo/OrchidDemo"],
            "mask_project_titles": True,
        },
        headers={"origin": "http://testserver"},
    )
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()

    # 结构化字段齐全
    assert isinstance(body["segments"], list) and len(body["segments"]) > 0
    assert isinstance(body["cards"], list) and len(body["cards"]) > 0
    assert isinstance(body["counts"], dict)
    assert isinstance(body["revision"], str) and body["revision"]
    assert body["alias_scope"] == "per_export"
    assert body["project_count"] >= 1

    # Project 与工作区均脱敏
    assert "OrchidDemo" not in body["redacted_text"]
    assert "{{Project_" in body["redacted_text"]
    assert "{{WORKSPACE_" in body["redacted_text"]

    # L1 凭据绝不泄露原文、首字符、长度或去重数，且两个不同 sk- 合并为同一类别卡计数=2
    raw_dump = resp.text
    assert secret_a not in raw_dump
    assert secret_b not in raw_dump
    secret_cards = [c for c in body["cards"] if c["kind"] == "irreversible"]
    assert len(secret_cards) == 1
    sc = secret_cards[0]
    assert sc["count"] == 2
    assert "masked_hint" not in sc
    assert "raw" not in sc
    assert "length" not in sc
    assert "distinct" not in sc


def test_r16_audit_redact_test_enforces_auth_same_origin_and_8192_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R16: 保留鉴权、同源校验与 8192 字符上限。"""
    client = _make_authed_client(tmp_path, monkeypatch)

    # 跨源被拒
    bad_origin = client.post(
        "/api/audit/redact-rules/test",
        json={"sample": "hello"},
        headers={"origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 401

    # 超 8192 字符被拒
    too_long = client.post(
        "/api/audit/redact-rules/test",
        json={"sample": "a" * 8193},
        headers={"origin": "http://testserver"},
    )
    assert too_long.status_code == 400


def test_preview_category_names_match_runtime_and_hints_do_not_echo_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.app.audit.redact import RedactRulesConfig, save_redact_rules_config

    client = _make_authed_client(tmp_path, monkeypatch)
    save_redact_rules_config(
        RedactRulesConfig(legacy_regex_patterns=["trial-regex-value"]),
        preserve_legacy_regex=False,
    )
    keyword = "SyntheticKeyword"
    project = "SyntheticProject"
    aws = "AKIA" + "A" * 16
    sample = (
        f"{keyword} {project}\n{aws}\n10.12.13.14\n240.1.2.3\n"
        "https://example.invalid/path?token=test-query-value\ntrial-regex-value"
    )
    resp = client.post(
        "/api/audit/redact-rules/test",
        json={"sample": sample, "profile": "strict", "keywords": [keyword],
              "project_titles": [project]},
        headers={"origin": "http://testserver"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body["counts"]) == {
        "custom_keyword", "project", "aws_key", "private_ip", "public_ip",
        "url_secret_query", "custom_pattern",
    }
    assert body["counts"] == body["redaction"]["by_kind"]
    for name in (keyword, project, aws, "test-query-value", "trial-regex-value"):
        assert name not in resp.text
    for card in body["cards"]:
        assert card["category"] in body["counts"]
        if card["category"] in ("custom_keyword", "project"):
            assert card["masked_hint"] == "•••"
        if card["kind"] == "irreversible":
            assert "masked_hint" not in card
