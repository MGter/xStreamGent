"""Independent synthetic closure of the 12/30 audit patch review."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.privacy_execution import PrivacyExecution
from xsgent.agent.session import SessionStore
from xsgent.agent.trace_audit import build_lifecycle_traces_audit
from xsgent.app.audit.redact import (
    project_rsi_stats_only,
    project_session_stats_only,
    project_traces_stats_only,
)
from xsgent.app.audit.root_cause import build_cost_leaderboard, extract_logical_requests
from xsgent.app.audit.tools_audit import aggregate_tools_and_commands
from xsgent.llm import ToolCall
from xsgent.privacy_proxy import PrivacyPolicySnapshot, PrivacyScope, transform_outbound_request
from xsgent.redact_engine import CustomTermRule


def test_live_filename_term_can_still_be_restored(tmp_path: Path) -> None:
    policy = PrivacyPolicySnapshot(enabled=True, custom_terms=(CustomTermRule("SyntheticPlugin"),))
    scope = PrivacyScope(key=b"T" * 32)
    view = transform_outbound_request(
        [{"role": "user", "content": "SyntheticPlugin.core.cpp"}], None, policy=policy, scope=scope
    )
    term = next(a for a in view.issued_aliases if a.startswith("{{CUSTOM_TERM_"))
    assert not any(a.startswith("{{HOST_") for a in view.issued_aliases)
    prep = PrivacyExecution.prepare(
        ToolCall("c", "read_file", json.dumps({"path": term + ".core.cpp"})),
        policy=policy,
        scope=scope,
        issued_aliases=view.issued_aliases,
        expected_generation=scope.generation,
        workspace_root=tmp_path,
    )
    assert json.loads(prep.restored_arguments)["path"] == "SyntheticPlugin.core.cpp"


def test_stats_only_diagnostic_rule_is_closed_vocabulary() -> None:
    raw = {
        "diagnostics": {
            "issues": [
                {"rule_id": "R99_SYNTHETIC_BUSINESS_CANARY", "severity": "high", "count": 1},
                {"rule_id": "R01_CMD_TIMEOUT", "severity": "high", "count": 2},
                {"rule_id": "R01", "severity": "high", "count": 3},
            ]
        }
    }
    projected = project_session_stats_only(raw)
    assert [r["code"] for r in projected["diagnostics"]["issues"]] == [
        None,
        "R01_CMD_TIMEOUT",
        "R01",
    ]
    assert "CANARY" not in json.dumps(projected)


@pytest.mark.parametrize("reverse", [False, True])
def test_filter_measurement_order_and_session_identity(reverse: bool) -> None:
    events: list[dict[str, Any]] = [
        {"type": "context/filtered", "session_id": "s1", "call_id": "c"},
        {
            "type": "tool/executed",
            "session_id": "s1",
            "call_id": "c",
            "cmd": {
                "output_compacted": True,
                "output_raw_chars": 1300,
                "output_compacted_chars": 100,
            },
        },
        {"type": "context/filtered", "session_id": "s2", "call_id": "c", "chars_saved": 7},
        {"type": "context/filtered", "session_id": "s2", "call_id": "other"},
    ]
    if reverse:
        events.reverse()
    raw = build_lifecycle_traces_audit(session_events=events, choice_events=[], global_events=[])
    result = project_traces_stats_only(raw)["truncation"]
    assert result["output_filtered_count"] == 3
    assert result["chars_saved"] == 1207
    assert result["chars_saved_observed"] == 2
    assert result["chars_saved_missing"] == 1
    assert result["chars_saved_conflicts"] == 0


def test_conflicting_equal_rank_measurements_are_not_invented() -> None:
    events = [
        {"type": "context/filtered", "session_id": "s1", "call_id": "c", "chars_saved": 5},
        {"type": "context/filtered", "session_id": "s1", "call_id": "c", "chars_saved": 9},
    ]
    result = build_lifecycle_traces_audit(
        session_events=events, choice_events=[], global_events=[]
    )["truncation"]
    assert result["output_filtered_count"] == 1
    assert result["chars_saved"] == 0
    assert result["chars_saved_missing"] == result["chars_saved_conflicts"] == 1


def test_legacy_aux_ids_are_independent_and_observations_not_causal() -> None:
    rows = [
        {
            "type": "llm/call",
            "turn_id": "t",
            "step": 2,
            "purpose": purpose,
            "usage": {"prompt_tokens": 10},
        }
        for purpose in ["main", "suggest", "suggest", "main"]
    ]
    requests = extract_logical_requests("s", rows)
    assert len({r["request_id"] for r in requests}) == 3
    doc = {"session": {"id": "s"}, "context_and_cache": {"compactions": [{}, {}]}}
    board = build_cost_leaderboard([doc], logical_requests=requests)
    assert board["totals"]["requests"] == 3
    assert board["identity_basis"] == {"legacy_main_step": 1, "legacy_observation": 2}
    assert board["operational_observations"] == {"compaction_churn": 1}
    assert board["items"][0]["primary_cause"] == "unattributed"
    projected = project_rsi_stats_only({"cost_leaderboard": board})
    assert projected["operational_observations"] == {"compaction_churn": 1}


@pytest.mark.parametrize("main_count", [0, 1, 2])
def test_configured_model_is_distinct_from_observed_routes(main_count: int) -> None:
    raw = {
        "session": {"model": "fixture-default"},
        "tokens_and_cost": {
            "by_model": {
                f"fixture-main-{i}": {"calls": 1, "measured": 1} for i in range(main_count)
            },
            "aux_by_model": {"fixture-aux": {"calls": 2, "measured": 1}},
        },
    }
    result = project_session_stats_only(raw)
    assert result["session"]["configured_model"] not in result["usage"].get("by_model", {})
    if main_count == 1:
        assert result["session"]["model"] in result["usage"]["by_model"]
    else:
        assert result["session"]["model"] is None
    assert len(result["usage"]["aux_by_model"]) == 1
    assert "fixture-" not in json.dumps(result)


def test_duration_samples_are_finite_nonnegative_and_fractional() -> None:
    events = [
        {"type": "tool/executed", "tool": "read_file", "status": "ok", "exec_ms": v}
        for v in [True, -10, float("nan"), float("inf"), 12.75, 0, None]
    ]
    audit = aggregate_tools_and_commands(events, events, [], [], {}, defer_builtin_enabled=False)
    result = audit["tools"]["by_tool"][0]
    assert result["calls"] == 7
    assert result["duration_samples"] == 2
    assert result["total_ms"] == 12.75
    assert result["avg_ms"] == 6.38
    assert result["duration_coverage"] == 0.2857
    safe = project_session_stats_only(audit)
    assert next(iter(safe["tools"]["by_name"].values()))["duration_coverage"] == 0.2857


async def test_download_claims_busy_before_streaming_request_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_audit_1230_web_regressions import _client, _login, _seed

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    sid = _seed(store, tmp_path, "fixture")
    entered, release = asyncio.Event(), asyncio.Event()
    async with _client(store, tmp_path) as client:
        await _login(client)
        preview = await client.post("/api/audit/export/preview", json={})
        dry = await client.post(
            "/api/audit/export/dry-run",
            json={"previewId": preview.json()["previewId"], "session_ids": [sid]},
        )

        async def body():
            entered.set()
            await release.wait()
            yield json.dumps({"planId": dry.json()["planId"]}).encode()

        download = asyncio.create_task(
            client.post(
                "/api/audit/export/bundle",
                content=body(),
                headers={"Content-Type": "application/json", "Origin": "http://testserver"},
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            concurrent = await client.post("/api/audit/export/preview", json={})
            assert concurrent.status_code == 429
        finally:
            release.set()
            result = await download
        assert result.status_code == 200
        assert (await client.post("/api/audit/export/preview", json={})).status_code == 200


async def test_cancelled_streaming_download_releases_busy_and_preserves_unclaimed_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_audit_1230_web_regressions import _client, _login, _seed

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    sid = _seed(store, tmp_path, "fixture")
    entered, release = asyncio.Event(), asyncio.Event()
    async with _client(store, tmp_path) as client:
        await _login(client)
        preview = await client.post("/api/audit/export/preview", json={})
        dry = await client.post(
            "/api/audit/export/dry-run",
            json={"previewId": preview.json()["previewId"], "session_ids": [sid]},
        )

        async def body():
            entered.set()
            await release.wait()
            yield json.dumps({"planId": dry.json()["planId"]}).encode()

        task = asyncio.create_task(
            client.post(
                "/api/audit/export/bundle",
                content=body(),
                headers={"Content-Type": "application/json", "Origin": "http://testserver"},
            )
        )
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The body was never accepted, so the old plan is still available once.
        result = await client.post(
            "/api/audit/export/bundle", json={"planId": dry.json()["planId"]}
        )
        assert result.status_code == 200
        assert (await client.post("/api/audit/export/preview", json={})).status_code == 200


async def test_rule_loader_failure_releases_claimed_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_audit_1230_web_regressions import _client, _login, _seed

    from xsgent.app.audit import redact

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    sid = _seed(store, tmp_path, "fixture")
    original = redact.load_redact_rules_config
    fail = False

    def loader(*args: Any, **kwargs: Any):
        if fail:
            raise RuntimeError("synthetic failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(redact, "load_redact_rules_config", loader)
    async with _client(store, tmp_path) as client:
        await _login(client)
        preview = await client.post("/api/audit/export/preview", json={})
        dry = await client.post(
            "/api/audit/export/dry-run",
            json={"previewId": preview.json()["previewId"], "session_ids": [sid]},
        )
        fail = True
        result = await client.post(
            "/api/audit/export/bundle", json={"planId": dry.json()["planId"]}
        )
        assert result.status_code == 500
        fail = False
        # A failed verification consumes the claim; no stale plan can be reused.
        assert (
            await client.post("/api/audit/export/bundle", json={"planId": dry.json()["planId"]})
        ).status_code == 409
        assert (await client.post("/api/audit/export/preview", json={})).status_code == 200


def test_legacy_mirrored_filter_measurements_preserve_source_multiplicity() -> None:
    base = {
        "type": "context/filtered", "session_id": "synthetic",
        "at": "2020-01-01T00:00:00Z", "chars_saved": 10,
    }
    result = build_lifecycle_traces_audit(
        session_events=[dict(base, turn_id="t1"), dict(base, turn_id="t2")],
        global_events=[dict(base), dict(base), dict(base, chars_saved=3)],
        choice_events=[],
    )["truncation"]
    assert result["output_filtered_count"] == 3
    assert result["chars_saved"] == 23
    assert result["chars_saved_observed"] == 3
