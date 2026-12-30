"""Supplemental synthetic cases from a second audit review.

Do not copy any operational example or value from the source review.
strict xfail is a precise unresolved contract, not a production fix.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.session import SessionStore
from xsgent.agent.trace_audit import build_lifecycle_traces_audit
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.redact import (
    KeywordRule,
    RedactionSession,
    RedactRulesConfig,
    project_rsi_stats_only,
    project_session_stats_only,
    project_traces_stats_only,
    redact_text,
)
from xsgent.app.audit.scoped_export import ExportSelection, build_scoped_export_bundle
from xsgent.config import ModelPrice


def _seed(tmp_path: Path, events: list[dict[str, Any]]) -> tuple[SessionStore, str]:
    store = SessionStore(tmp_path / "sessions")
    sess = store.create(tmp_path)
    for event in events:
        sess.append_audit_event(event)
    return store, sess.id


def _call(model: str = "synthetic-model-one", step: int = 1) -> dict[str, Any]:
    return {
        "type": "llm/call",
        "request_id": f"synthetic-request-{step}",
        "turn_id": "synthetic-turn",
        "step": step,
        "purpose": "main",
        "status": "ok",
        "model": model,
        "usage": {
            "prompt_tokens": 200,
            "completion_tokens": 50,
            "total_tokens": 250,
            "cached_tokens": 0,
            "cache_reported": True,
        },
    }


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-039: bare mesh-network FQDN in HostName remains in strict text",
)
def test_ac039_bare_mesh_hostname_is_masked() -> None:
    host = "fictional-endpoint.synthetic-tail.ts.net"
    red = RedactionSession(profile="strict", config=RedactRulesConfig())
    cleaned = redact_text(f"HostName {host}", profile="strict", session=red)
    assert host not in cleaned and ".ts.net" not in cleaned


@pytest.mark.parametrize(
    "text",
    [
        "ssh example-user@fictional-endpoint.synthetic-tail.ts.net",
        "https://fictional-endpoint.synthetic-tail.ts.net:18443/api",
        "ping fixture-node.example.internal",
    ],
)
def test_ac039_existing_sshtarget_url_and_internal_host_control(text: str) -> None:
    red = RedactionSession(profile="strict", config=RedactRulesConfig())
    cleaned = redact_text(text, profile="strict", session=red)
    assert ".ts.net" not in cleaned and ".internal" not in cleaned
    # A URL or email alias may already be equally safe in its own context.
    assert "{{" in cleaned or "<REDACTED:" in cleaned


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-040: model fallback and report presentation do not use observed single route",
)
def test_ac040_single_route_observed_in_real_zip(tmp_path: Path) -> None:
    store, sid = _seed(tmp_path, [_call()])
    raw = build_session_audit(store, sid)
    assert raw["session"]["model"] is None
    assert list(raw["tokens_and_cost"]["by_model"]) == ["synthetic-model-one"]
    target = tmp_path / "export.zip"
    build_scoped_export_bundle(
        store,
        ExportSelection(session_ids=[sid]),
        out_path=target,
        rules_config=RedactRulesConfig(),
    )
    with zipfile.ZipFile(target) as zf:
        metrics = json.loads(zf.read(next(n for n in zf.namelist() if n.endswith("/metrics.json"))))
        report = zf.read(next(n for n in zf.namelist() if n.endswith("/report.md"))).decode()
        assert all(b"synthetic-model-one" not in zf.read(n) for n in zf.namelist())
        assert metrics["session"]["model"] is not None
        assert "模型：None" not in report


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-040: multiple observed routes lack anonymized per-model usage projection",
)
def test_ac040_multiple_routes_do_not_choose_unobserved_default(tmp_path: Path) -> None:
    store, sid = _seed(tmp_path, [_call(), _call("synthetic-model-two", step=2)])
    raw = build_session_audit(store, sid)
    assert len(raw["tokens_and_cost"]["by_model"]) == 2
    result = project_session_stats_only(raw)
    assert "synthetic-model-one" not in json.dumps(result)
    assert "synthetic-model-two" not in json.dumps(result)
    # No claim that either route was the single session model.
    assert result["session"]["model"] is None
    assert len(result["usage"].get("by_model", {})) == 2


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-041: measured durations and denominator disappear in projection",
)
def test_ac041_mean_uses_observed_duration_samples_not_all_calls(tmp_path: Path) -> None:
    store, sid = _seed(
        tmp_path,
        [
            {
                "type": "tool/executed",
                "tool": "read_file",
                "status": "ok",
                "call_id": "c1",
                "exec_ms": 50,
            },
            {
                "type": "tool/executed",
                "tool": "read_file",
                "status": "ok",
                "call_id": "c2",
                "exec_ms": 150,
            },
            {"type": "tool/executed", "tool": "read_file", "status": "ok", "call_id": "c3"},
        ],
    )
    raw = build_session_audit(store, sid)
    assert raw["tools"]["by_tool"][0]["calls"] == 3
    assert raw["tools"]["by_tool"][0]["total_ms"] == 200
    result = project_session_stats_only(raw)
    row = next(iter(result["tools"]["by_name"].values()))
    assert row["avg_ms"] == 100
    assert row["duration_samples"] == 2


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-042: distinct RSI subgroups become indistinguishable after projection",
)
def test_ac042_registry_preserves_anonymous_subgroup_identity() -> None:
    registry = [
        {
            "key": "TOOL_ERROR:fixture-tool-x",
            "rule_id": "TOOL_ERROR",
            "prefix": "fixture-tool-x",
            "severity": "medium",
            "status": "unreviewed",
            "occurrences": 3,
            "affected_sessions": 1,
            "priority_score": 30.0,
        },
        {
            "key": "TOOL_ERROR:fixture-tool-y",
            "rule_id": "TOOL_ERROR",
            "prefix": "fixture-tool-y",
            "severity": "medium",
            "status": "unreviewed",
            "occurrences": 2,
            "affected_sessions": 1,
            "priority_score": 20.0,
        },
    ]
    projected = project_rsi_stats_only({"failure_registry": registry})
    rows = projected["registry"]
    assert sum(r["occurrences"] for r in rows) == 5
    assert "fixture-tool" not in json.dumps(projected)
    # Distinct anonymized subgroups avoid naive sum of overlapping affected sessions.
    assert len({r.get("group_alias") for r in rows}) == 2
    assert all(r.get("group_alias") for r in rows)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-043: explicit zero-event session is not distinguished from substantive session",
)
def test_ac043_export_retains_empty_marker_without_silently_dropping(tmp_path: Path) -> None:
    store, sid = _seed(
        tmp_path,
        [
            {
                "type": "message",
                "message": {"role": "user", "content": "synthetic pending request"},
            },
        ],
    )
    empty_session = store.create(tmp_path)
    empty_session.append_audit_event({"type": "session/title", "title": "fixture metadata only"})
    empty = empty_session.id
    target = tmp_path / "scope.zip"
    build_scoped_export_bundle(
        store,
        ExportSelection(
            session_ids=[sid, empty], text_session_ids=[sid, empty], content_mode="full_text"
        ),
        out_path=target,
        rules_config=RedactRulesConfig(),
    )
    with zipfile.ZipFile(target) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        assert len(manifest["sessions"]) == 2
        sizes = [zf.getinfo(n).file_size for n in zf.namelist() if n.endswith("/events.jsonl")]
        assert sizes.count(0) == 1
        assert manifest["scope"].get("empty_text_session_count") == 1
        assert sorted(s["text_empty"] for s in manifest["sessions"]) == [False, True]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-044: actual effort mode discarded even when captured in event",
)
def test_ac044_mixed_effort_modes_and_unsupported_gate_stay_distinct() -> None:
    events = [
        {
            "type": "harness/effort_policy",
            "mode": "observe",
            "reason": "escalate:example",
            "applied": False,
        },
        {
            "type": "harness/effort_policy",
            "mode": "enforce",
            "reason": "unsupported_by_provider",
            "applied": False,
        },
        {
            "type": "harness/effort_policy",
            "mode": "enforce",
            "reason": "escalate:example",
            "applied": True,
        },
        {"type": "harness/effort_policy", "applied": False},
    ]
    raw = build_lifecycle_traces_audit(session_events=events, choice_events=[], global_events=[])
    out = project_traces_stats_only(raw)["effort_policy"]
    assert out["total"] == 4 and out["applied"] == 1
    assert out.get("by_mode") == {"observe": 1, "enforce": 2, "unknown": 1}


def test_ac045_cost_opt_in_all_aggregates_and_strict_temporal_privacy(tmp_path: Path) -> None:
    store, sid = _seed(tmp_path, [_call()])
    prices = {
        "synthetic-model-one": ModelPrice(
            model="synthetic-model-one",
            currency="USD",
            input_per_million=2,
            output_per_million=3,
        )
    }
    forbidden = {
        "known_cost_usd",
        "known_cost_usd_partial",
        "priced_requests",
        "unpriced_requests",
        "priced_calls",
        "unpriced_calls",
    }

    def keys(value):
        if isinstance(value, dict):
            return set(value) | set().union(*(keys(v) for v in value.values()))
        if isinstance(value, list):
            return set().union(*(keys(v) for v in value))
        return set()

    for include in [False, True]:
        out = tmp_path / f"fixture-{include}.zip"
        build_scoped_export_bundle(
            store,
            ExportSelection(session_ids=[sid], include_cost=include),
            out_path=out,
            rules_config=RedactRulesConfig(),
            prices=prices,
        )
        with zipfile.ZipFile(out) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            assert manifest["scope"]["from"] is None
            assert manifest["scope"]["to"] is None
            assert manifest["scope"]["timezone"] is None
            data = [
                json.loads(zf.read(n))
                for n in zf.namelist()
                if n.endswith(("/metrics.json", "summary/audit-multi.json", "summary/rsi.json"))
            ]
            assert len(data) == 3
            if include:
                assert all("known_cost_usd" in keys(doc) for doc in data)
            else:
                assert not any(forbidden & keys(doc) for doc in data)


def test_ac045_overlap_keeps_json_lines_and_masks_fixture_secret(tmp_path: Path) -> None:
    fixture_token = "sk-SYNTHETIC_OVERLAP_FIXTURE_0123456789abcdef"
    term = "SyntheticOverlapCanary"
    raw = (
        f"PRE-{term}\n"
        f"https://fixture-user:fictional-pass@{term}.fixture.invalid/api?token={fixture_token}\n"
        "POST"
    )
    store, sid = _seed(tmp_path, [{"type": "message", "message": {"role": "user", "content": raw}}])
    target = tmp_path / "fixture.zip"
    build_scoped_export_bundle(
        store,
        ExportSelection(session_ids=[sid], text_session_ids=[sid], content_mode="full_text"),
        out_path=target,
        rules_config=RedactRulesConfig(keywords=[KeywordRule(id="fixture-keyword", term=term)]),
    )
    with zipfile.ZipFile(target) as zf:
        msg = next(
            e["message"]["content"]
            for n in zf.namelist()
            if n.endswith("/events.jsonl")
            for line in zf.read(n).splitlines()
            if (e := json.loads(line))["type"] == "message"
        )
        assert len(msg.splitlines()) == 3 and msg.endswith("\nPOST")
        assert fixture_token not in msg and term not in msg and "fictional-pass" not in msg
