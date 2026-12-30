"""Regression guard for the engine → backend projection → browser labels contract."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from xsgent.agent.privacy_context import safe_privacy_event
from xsgent.redact_engine import (
    CustomRegexRule,
    CustomTermRule,
    RedactionPolicySnapshot,
    RedactionScope,
    redact,
)
from xsgent.redaction_categories import (
    LEGACY_CATEGORY_ALIASES,
    SAFE_REDACTION_CATEGORIES,
    SECRET_REDACTION_CATEGORIES,
    canonical_redaction_category,
    project_redaction_counts,
)

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "xsgent"


def _engine_irreversible_placeholders() -> set[str]:
    engine = ast.parse((SRC_ROOT / "redact_engine.py").read_text(encoding="utf-8"))
    return {
        marker
        for node in ast.walk(engine)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        for marker in re.findall(r"<REDACTED:[a-z_]+>", node.value)
    }


def test_browser_irreversible_placeholder_contract_matches_engine() -> None:
    """Compare the closed preview grammar with all engine literal placeholders."""
    js = (SRC_ROOT / "web/static/js/redact_preview_state.js").read_text(encoding="utf-8")
    match = re.search(r"const IRREVERSIBLE_PATTERN = /\^<REDACTED:\(\?:([a-z_|]+)\)>\$/;", js)
    assert match is not None, "preview marker grammar changed; review the contract"
    accepted = {f"<REDACTED:{kind}>" for kind in match.group(1).split("|")}
    assert accepted == _engine_irreversible_placeholders()


def test_browser_redaction_category_contract_matches_python() -> None:
    """Strict JSON literals in the ES module are easy to compare without Node."""
    js = (SRC_ROOT / "web/static/js/redaction_categories.js").read_text(encoding="utf-8")

    def public_map(name: str) -> dict:
        match = re.search(rf"export const {name} = Object\.freeze\((\{{.*?\}})\);", js, re.S)
        assert match is not None
        return json.loads(match.group(1))

    labels = public_map("CATEGORY_LABELS")
    assert labels.keys() == SAFE_REDACTION_CATEGORIES
    assert {key for key, val in labels.items() if val["tone"] == "secret"} == (
        SECRET_REDACTION_CATEGORIES
    )
    assert all(val["label"] for val in labels.values())
    assert public_map("LEGACY_CATEGORY_ALIASES") == LEGACY_CATEGORY_ALIASES


def test_engine_category_literals_remain_in_closed_projection_vocabulary() -> None:
    """Catch newly added scanner kinds, including simple conditional/loop expressions."""
    engine = ast.parse((SRC_ROOT / "redact_engine.py").read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(engine):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            expr = None
            if node.func.id == "Span":
                expr = next((kw.value for kw in node.keywords if kw.arg == "kind"), None)
            elif node.func.id == "_add" and len(node.args) > 2:
                expr = node.args[2]
            if expr is not None:
                names.update(
                    v.value
                    for v in ast.walk(expr)
                    if isinstance(v, ast.Constant) and isinstance(v.value, str)
                )
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "kind" for target in node.targets
        ):
            names.update(
                v.value
                for v in ast.walk(node.value)
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
        if isinstance(node, ast.For) and isinstance(node.target, ast.Tuple):
            if not node.target.elts or not isinstance(node.target.elts[0], ast.Name):
                continue
            if node.target.elts[0].id != "kind" or not isinstance(node.iter, ast.Tuple):
                continue
            for row in node.iter.elts:
                if (
                    isinstance(row, ast.Tuple)
                    and row.elts
                    and isinstance(row.elts[0], ast.Constant)
                    and isinstance(row.elts[0].value, str)
                ):
                    names.add(row.elts[0].value)
    assert names
    assert all(canonical_redaction_category(name) is not None for name in names)


def test_actual_scanner_kinds_survive_live_telemetry_projection() -> None:
    policy = RedactionPolicySnapshot(
        profile="strict",
        workspaces=("/srv/work/ExampleProject",),
        project_titles=("ExampleProject",),
        home_dir="/opt/demo-home",
        custom_terms=(CustomTermRule(term="TrialWord"),),
        custom_regexes=(CustomRegexRule(pattern=re.compile("regex-match"), kind="custom_regex_1"),),
        secret_values=("synthetic-value",),
    )
    fixtures = {
        "aws_key": "AKIA" + "A" * 16,
        "private_ip": "10.12.13.14",
        "public_ip": "240.1.2.3",
        "ipv6": "fd00::1",
        "url_secret_query": "https://example.invalid/path?token=demo-query-token",
        "url_credential": "https://alice:fakepassword@example.invalid/file",
        "url": "https://example.invalid/path",
        "custom_keyword": "TrialWord",
        "custom_regex_1": "regex-match",
        "project": "ExampleProject",
        "workspace": "/srv/work/ExampleProject/f.py",
        "home": "/opt/demo-home/cache",
        "path": r"\\server\share\doc.txt",
        "username": "/home/tester/file.log",
        "host": "tui@demo-machine:9000",
        "internal_host": "host-test.internal",
        "ssh_target": "ssh alice@dev.local:22",
        "email": "someone@example.invalid",
        "overlap": "tui@demo.local:9000",
        "auth_header": "Authorization: Bearer zzsyntheticsecret123",
        "cookie_header": "Cookie: session=sample",
        "bearer": "Bearer zzsyntheticsecret123",
        "secret_kv": 'password="hello987654321"',
        "secret": "synthetic-value",
        "private_key": "-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----",
        "api_key_sk": "sk-" + "A" * 20,
        "github_token": "ghp_" + "A" * 36,
        "slack_token": "xoxb-" + "A" * 15,
        "google_api_key": "AIza" + "A" * 35,
        "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl1234",
        "webhook_url": "https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXXXXXX",
        "gitlab_token": "glpat-" + "A" * 24,
        "hf_token": "hf_" + "A" * 24,
        "npm_token": "npm_" + "A" * 24,
        "pypi_token": "pypi-AgEI" + "A" * 24,
        "tailscale_key": "tskey-auth-" + "A" * 16,
        "stripe_key": "sk_live_" + "A" * 20,
        "phone": "phone: +1-555-019-2834",
        "address": "address: 123 Example Lane, Apt 4B",
        "id_card": "id_card: 110101199001011234",
        "passport": "passport: E12345678",
    }
    markers: set[str] = set()
    for engine_kind, sample in fixtures.items():
        result = redact(sample, policy_snapshot=policy, scope=RedactionScope())
        assert engine_kind in result.counts
        markers.update(
            segment.text for segment in result.segments if segment.kind == "irreversible"
        )
        event = safe_privacy_event(
            {"type": "privacy/request_sent", "counts": result.counts, "processing_ms": 0.125}
        )
        assert event is not None
        assert event["processing_ms"] == 0.125
        canonical = canonical_redaction_category(engine_kind)
        assert canonical is not None
        assert event["counts"][canonical] == result.counts[engine_kind]
    assert {canonical_redaction_category(k) for k in fixtures} == SAFE_REDACTION_CATEGORIES - {"ip"}
    # NFKC-invalid netloc takes the malformed-URL fail-closed branch.
    malformed = redact("https://x／y.invalid/path", policy_snapshot=policy, scope=RedactionScope())
    markers.update(segment.text for segment in malformed.segments if segment.kind == "irreversible")
    assert markers == _engine_irreversible_placeholders()


def test_category_projection_aggregates_legacy_without_raw_labels() -> None:
    counts = {
        "aws_key": 1,
        "aws_access_key": 2,
        "custom_keyword": 1,
        "custom_term": 2,
        "custom_pattern": 1,
        "custom_regex_101": 2,
        "private_ip": 1,
        "public_ip": 1,
        "unknown-key-with-private-text": 100,
        "secret": True,
        "host": -1,
    }
    expected = {
        "aws_key": 3,
        "custom_keyword": 3,
        "custom_pattern": 3,
        "private_ip": 1,
        "public_ip": 1,
    }
    assert project_redaction_counts(counts) == expected
    event = safe_privacy_event({"type": "privacy/request_sent", "counts": counts})
    assert event is not None and event["counts"] == expected


def test_generic_physical_address_label_redacts_without_technical_false_positives() -> None:
    policy = RedactionPolicySnapshot(profile="strict", mask_ips=False, mask_macs=False)
    for sample in (
        "address: 123 Example Lane, Apt 4B",
        "addr=456 Oak Street, Suite 200",
        "地址：北京市朝阳区建国路 1 号",
        "地址：北京市朝阳区，建国路1号",
        '{"address": "123 Example Lane, Apt 4B"}',
        "address: P.O. Box 1234",
    ):
        res = redact(sample, policy_snapshot=policy, scope=RedactionScope())
        assert "address" in res.counts, sample
        assert "<REDACTED:address>" in res.text, sample
        assert "建国路" not in res.text and "Example Lane" not in res.text, sample
    for benign in (
        "IP address: 10.12.13.14",
        "MAC address: aa:bb:cc:dd:ee:ff",
        "memory address: 0x7fff1234abcd",
        "address: localhost:8080",
        "bind address: 0.0.0.0:3000",
        "email address: user@example.invalid",
        "address: 10.23.45.67, device unit 5",
        "address: api.example.invalid, 中国区节点",
        "address: 数据通路",
        "address: fd12::abcd",
    ):
        res = redact(benign, policy_snapshot=policy, scope=RedactionScope())
        assert "address" not in res.counts, benign
        assert "<REDACTED:address>" not in res.text, benign
